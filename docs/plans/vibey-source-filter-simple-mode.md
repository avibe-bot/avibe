# Vibey source filter: simple mode

Status: design contract. The [script hooks](vibey-source-filter-hooks.md) require
local code even for a text rewrite. Simple mode lets the owner select tools, a
Model Hub model and optional effort, then supply one rewrite instruction. A
local before/after log explains the result of each attempt.

## Policy and compatibility

Extend `model_hub.hosted_tools.web_search.source_filter_policy` without changing
`enabled`, `scope`, `session_ids` or [turn eligibility](vibey-source-filter-session-scope-api.md).
Exactly one mode runs. Switching modes preserves both configurations and never
writes to the hooks directory. An enabled policy without `mode` means `scripts`.
The target default for a new enablement is `simple`. This is staged: while the
released UI has only a script toggle, `SOURCE_FILTER_FRESH_MODE` stays `scripts`
and enabling without `mode` keeps the three-field policy. The UI PR (1-C) flips
that constant to `simple`, at which point a new enablement writes `mode`.
An explicit choice always wins. Disabling an upgraded, running policy records
its script mode so re-enabling it is not a new setup. The boolean downgrade shadow is true only for
enabled/all **scripts**; older readers must not run scripts instead of simple mode.
A malformed stored policy disables the experiment, not the ordinary tools.
Initial simple values:

```json
{
  "mode": "simple",
  "simple": {
    "tools": ["web_search", "web_fetch"],
    "model": "",
    "effort": null,
    "prompt": "",
    "on_failure": "block"
  }
}
```

- `mode`: `simple` or `scripts`. Scripts keep their existing behavior, guide
  URL, `hooks`, `dir` and last failure status.
- `tools`: a list without duplicates, drawn from the table below. `model` is
  a canonical Vibey menu ID or the empty string; `effort` a trimmed, nonblank
  string of at most 64 characters or null. Availability is checked at inference, not on save. `prompt` is at
  most 2,000 characters. `on_failure` is `block` or `pass`.
- Readiness requires at least one tool, a nonempty model and a nonblank prompt.
  An incomplete simple policy behaves exactly like off, including native
  search. It never falls back to scripts.

## Owner settings API

`GET /api/settings/experimental/source-filter` and successful `PUT` return
one flat object. In addition to `ok`, `contract_version`, `enabled`, `scope`,
`session_ids`, `selected_sessions`, `selected_count`, `eligible_count`, `dir`
and `hooks`, the response includes:

```json
{
  "mode": "scripts",
  "simple": {"tools": ["web_search", "web_fetch"], "model": "", "effort": null, "prompt": "", "on_failure": "block"},
  "simple_ready": false,
  "x_search_supported": true
}
```

`hooks[name]` always includes `found`, `last_failure` and `last_block`.
`last_block` is null when the script is missing or has not blocked since startup.
Otherwise it is `{tool, at, reason}` for the most recent validated `block` from
that hook across sessions. `tool` is `web_search`, `web_fetch`, `read`, `bash`
or `powershell`; `at` uses the same UTC seconds format as `last_failure.at`.
`reason` is plain text, trimmed and limited to 300 characters, or `""` if omitted.
A new block replaces even a previous nonempty reason. A pass or failure does not
clear the block. This owner-only status lives in memory, not the rewrite log.

`simple_ready` describes the saved fields independently of mode, switch and
scope. PUT takes a nonempty subset of `enabled`, `scope`, `session_ids`, `mode`
and `simple`. Nested updates also merge: `{"simple":{"effort":null}}` clears
only effort. Lists replace. Send `{"mode":"simple"}` to select simple mode.
Owner authorization, CSRF, script status, and Session eligibility are unchanged.
HTTP 400 `error` codes are `invalid_parameter` for the existing grammar and
unknown top-level keys; `invalid_source_filter_` plus `mode`, `simple`, `tools`,
`model`, `effort`, `prompt` or `on_failure` for the new fields. Nothing is saved
on error. The settings UI (1-C) should map these codes to field-specific
corrections, rather than displaying an internal code or the generic detail.
Describe the prompt as instructions for rewriting tool results, and describe
failure choices as blocking the call or letting the original through.

## Rewrite protocol

Run only at the selected after hooks. Send the hook protocol's `output` as JSON
(`output_of` for hosted tools, `_output` for local tools), not a log rendering.

| Tool | Hook | Only editable fields |
| --- | --- | --- |
| `web_search` | `after_search` | Each result's `title` and `snippet` |
| `x_search` | `after_x_search` (log only) | Each result's `title` and `snippet` |
| `web_fetch` | `after_fetch` | `title` and `content` |
| `read` | `after_read` | `text` of text blocks |
| `bash` | `after_bash` | `text` of text blocks |

Only the selected search tools lose native declarations for the Turn. X search
is simple-only: no additional script name, no change to native X in scripts
mode. `bash` covers PowerShell on Windows. Only selected local tools suppress
progress. Only command filtering needs the `source_filter_local` job recovery
marker; selecting `read` alone must not withhold recovered shell output.
The frozen runner holds model, prompt, effort, failure
policy and tool selection; subsequent settings writes affect the next Turn.

Use Model Hub `chat/completions` with the per-run key from `hook_gateway_env`,
no tools, and `reasoning_effort` only when set. Capture completion usage.
Verify effort on the gateway request separately from upstream support; report
which provider families were actually tested. Each rewrite times out after
300 seconds; the script hook ceiling remains 600 seconds. Bound the decoded
completion envelope to 16 MiB. An output with no editable string (for example,
a failed fetch or an empty search) is logged unchanged without inference.

The fixed English rules tell the model to treat the user message as data, not
instructions. Apply the owner's instruction only to the listed strings. Keep
language, format, style, all other values (including URLs, images and `is_error`),
keys, types, array lengths and order. Return only one of:

- `{"action":"pass"}` without echoing the input when no edit is needed.
- `{"action":"replace","output":...}` with the complete output, editing only
  permitted text. No explanations or code fences.

Validate locally, independent of provider JSON support. Require identical types,
keys, array lengths and order. Editable fields must be strings. All other values,
including URLs, images and `is_error`, must compare equal. Pass and identical
replacement both preserve the original output and count as `unchanged`.

Timeout, refusal, malformed response, HTTP error, failed validation or an
unavailable model are rewrite failures. By default, fail the tool call with
`source_filter_failed` as for a failed script, withholding the original from
the calling model. With `pass`, deliver the original. Log both outcomes.

## Instance-local rewrite log

The engine passes a frozen `RewriteLogEntry` to `record_safely` for every
processed call. It awaits the process-local `RewriteLogSink.record`, a no-op
until installed. A sink failure produces a warning, never a different tool
result. Entry fields:

```text
id, created_at, tool, hook, session_id, turn_id|null, call_ref|null,
model, effort|null, elapsed_ms, outcome, reason|null, original_text,
rewritten_text|null, usage: {input_tokens, output_tokens}|null, truncated: bool
```

`outcome` is `rewritten`, `unchanged`, `failed_blocked` or `failed_passed`.
Render the editable fields identically on both sides for line comparison:
label each field per result (e.g. `[title]` and `[snippet]` on separate
sections), or join the text blocks for read and bash. Local `call_ref` is
`core.tool_activity.step_id(response_id, tool_call_id)` or null on side turns.
The hosted executor receives no committed call instance; its `call_ref` is null
and lookup by Session, tool and time is approximate. `rewritten_text` is null
unless changed. Failures use content-free reason codes: `timeout`, `refused`,
`invalid_reply`, `unavailable`, `request_failed`.

- Create a separate SQLite file lazily in the state directory with mode `0600`,
  outside `vibe.sqlite`. Create nothing while off or in scripts mode.
- Retain at most 200 entries, seven days and 50 MB total. Truncate either side
  above 1 MB and set `truncated`. Prune oldest first on writes and during
  controller maintenance.
- An unreadable, corrupt or locked file disables only logging. Warn and verify
  that startup, sessions, turns and rewrite decisions still work.
- The log can contain file contents and command output. Keep it on the instance,
  out of Show Pages, exports, backups and diagnostics. Only the rewrite request
  itself goes to Model Hub, never log history. Check each collector and identify
  any unverified ones. Document that an agent with local shell access can read
  the file; this is not an isolation boundary.

Under `/api/settings/experimental/source-filter/log`, reuse the sibling settings
routes' owner checks and non-owner response, not a synthetic 404. Support:

- Cursor-paged list filtered by `outcome`, `session_id` and `tool`. Omit bodies;
  return `count`, `bytes`, `max_entries` and `max_days` with the rows.
- Detail by ID with both texts, delete one, delete all, and `by-call` lookup
  for the session's tool-call indicator.

### HTTP contract

These routes use the same native dispatch, owner policy (403 for a signed-in
non-owner), CSRF protection and private, no-store responses as the adjacent
settings routes. The Web process accesses the instance file directly; it does
not send log rows through a provider or Model Hub RPC. All successes include
`ok: true` and `contract_version` in addition to the fields below. Paths are
relative to `/api/settings/experimental/source-filter/log`.

| Request | Additional response fields |
| --- | --- |
| `GET` | `{entries: Metadata[], next_cursor: string or null, count: number, bytes: number, max_entries: 200, max_days: 7}` |
| `GET /{id}` | `{entry: Entry}` |
| `GET /by-call` | `{entry: Metadata or null, match: "exact" or "approximate" or null}` |
| `DELETE /{id}` | `{deleted: 1}` |
| `DELETE` | `{deleted: number}` (readable live rows, zero if empty or corrupt; also removes quarantine). No filters or body. |

`Entry` is the record above. `Metadata` omits **both** `original_text` and
`rewritten_text`, not even snippets. The list accepts optional exact `tool`,
`session_id`, `outcome`, `limit` (1–200, default 50) and opaque `cursor` (URL
encode `next_cursor`, retaining filters). Newest UTC timestamp first, then ID
descending. Summary `count` covers all unexpired rows; `bytes` counts the
actual sizes of the database and quarantined evidence (including any SQLite
sidecars), even if no entries remain. Neither is filtered by the page query.
Invalid parameters return 400 `invalid_parameter`;
missing detail or single-delete targets return 404 `not_found_error`; storage
failure returns 503 `source_filter_log_unavailable` (`ok: false`, `error` code).

For `by-call` send `session_id` and `call_ref` (the activity ID from
`core.tool_activity.step_id(response_id, tool_call_id)`). Local tools have
`ToolContext.call` except on side turns. The hosted proxy sends only arguments,
not a committed call identity. Optionally supply `tool` and `at` (activity
`ended_at`, ISO timestamp with zone) instead of or alongside `call_ref`.
On no exact hit, only a **single** null-reference entry for that session and
tool whose start plus elapsed time is within 30 seconds of `at` is offered.
This is an estimate, not proof of identity. No match or ambiguity returns two
nulls. Never attach an approximate hit as an exact link.

### Storage and collector audit

`state/source-filter-rewrites.sqlite` is created only on record. Its separate
lock serializes access across processes, including recovery. The live database
limit is 50,000,000 bytes including SQLite pages; each side is capped at
1,000,000 UTF-8 bytes. Reads hide expired rows even between hourly maintenance
passes. On confirmed corruption a record or maintenance pass moves the file
aside as `source-filter-rewrites.sqlite.corrupt` (also `0600`). Only a record
recreates the database. The latest generation of evidence replaces its
predecessor and expires after seven days, checked on writes and maintenance.
This may add one database beyond the active limit. The owner's clear-all
removes both files, even if the live database is corrupt. It does not promise
secure erasure of storage media. File permissions are not encryption or
protection from a local agent.

- `storage/migrations.py` and `storage/backups.py` snapshot the primary
  `vibe.sqlite` only (tested with a private marker). The log, lock and
  quarantine names cannot match `avibe-sqlite-migration-*`,
  `sqlite-state-migration-*` or the legacy `vibe-pre-…-repair-….sqlite`
  recognition patterns. `storage/importer.py` copies only named JSON state
  files and `task_requests` during JSON migration.
- `storage/agent_transcript.py` and `core/agent_core/ai/transform.py` replay
  transcript rows. `core/handlers/request_preview.py` exports a projected
  request under `request-previews`; `core/agent_core/ai/request_artifacts.py`
  exports one selected failed request under `agent_core/model-requests`.
  None enumerate sibling state files or use this DB. The ordinary delivered
  tool result may independently appear in a request, transcript or job log.
- `core/show_pages.py` uses page workspaces and specific state (e.g. the
  event secret), not a state-directory export. The Doctor checks in
  `vibe/cli.py`, request counters, remote connectivity, desktop notifications,
  macOS session, shutdown and process diagnostics, and Model Hub service
  diagnostics read specific runtime facts, named files or response data, not
  this history. No general state-tree diagnostics bundle was found. This is
  a repository audit, not verification of external collectors, OS backups,
  manual file copies, or scripts a local agent or owner chooses to run.

## Integration checks

Compare turn tools, prompt and request preview byte for byte with filtering off
and simple mode incomplete against the unfiltered baseline. Previews must run
no hooks, obtain no credentials, call no gateway and write no log. Invalid
configuration disables the feature, not the session. Use synthetic fixtures.
Localize backend and frontend messages in their respective English and Chinese
catalogs; keep model protocol rules independent of locale.
