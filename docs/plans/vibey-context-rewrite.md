# Vibey context rewriting

## System prompt contract

Every system block is read-only. An instruction file, catalog or Agent setting
is the only place to change its content. The editor shows the system string a
Turn would actually send: **the result of the ordinary tier decision**, not
the live candidate. A warm Session can still show earlier file or catalog
content until the prefix refreshes. Listing adds no prompt copy or tool grants.

`await VibeyAgent.list_system_blocks(session_id, language=...)` is for trusted
controller callers under Member-floor (Owner or Member) authority. It reuses detached request preparation,
not dispatch, export or a provider call. In order, concatenate each block's `text` with
**no delimiter** to get the exact selected `system`. `chars` counts code points;
`estimated_tokens` rounds UTF-8 bytes / 4 up per span, not a provider count.
`label` and `hint` are localized separately from the prompt. `origin` describes
provenance, never permission. For `builtin`, `source_kind` is null and
`source_path` is a label, never a path to open. For `person`, `source_kind`
identifies the source: `instruction_file` (absolute `source_path`),
`skills_catalog`, `mcp_catalog` or `agent_instructions` (Agent settings).
The latter three have no path.
Only rendered content is in the list; no tool schemas, input environment,
conversation, private reasoning or diagnostics. A mismatch fails the read
rather than guessing boundaries or affecting a Turn.

### Actual order and ownership

The first spans come from `modules/agents/vibey/prompt.py` and `instructions.py`.
Everything after them is in `core/prompt_registry.py` order, selected by
`core/system_prompt_injection.py`, `core/managed_skills.py` and `core/mcp_hub/prompt.py`.
A module ID maps directly to the registry's `core/prompts/<filename>` label.
All rows below are **locked**, and built-in unless marked **person**.

| Stable ID(s), in order | When and what |
| --- | --- |
| `agent-identity`, `coding-rules` | Always. Vibey partner preamble for the built-in Agent, neutral otherwise; concise tool, ripgrep, parallel call, session-id, and final response guidelines (including `reply` if offered). Tool schemas are declared structurally without a duplicate `available-tools` prose list. |
| `base-capabilities-intro`, `agent-working-principles` | Always; placed before `<project_context>`. |
| `gpt-reporting-prompt`, `deepseek-news-prompt` | At most one, by the vendor of the resolved model (`FAMILY_SECTIONS`); placed before `<project_context>`. GPT's has one line more where a closing slip is asked for (`GPT_CHECKPOINT`). |
| `instruction-contract` | Always. Opens project context, with precedence when files apply; without files the subtree rule and closing tag are together here. |
| `file:<absolute path>` **person** | One per included file: global Avibe home `AGENTS.md`, then root through cwd, including a Bot's own home instructions. First readable of `AGENTS.override.md`, `AGENTS.md`, `AGENTS.MD`, `CLAUDE.md`, `CLAUDE.MD` per directory; realpath deduplication, worktree shadowing and blank filtering apply. The shared 65,536-byte budget goes to global then nearest first. Truncation notice stays in the cut span; omitted files have no separate row. |
| `instruction-close` | After rendered files: any omitted-file notice and the closing tag. |
| `bot-identity-prompt`, `bot-memory-prompt`, `bot-main-prompt`, `bot-harness-prompt` | Bot Agent in its own directory, including forks. Main guidance only for the built-in Bot. Identity fields are part of the locked template. No automatic loading of memory directories. |
| `base-capabilities-body` | Always. |
| `skills-prompt` | Advertisable Skills page present. |
| `show-pages-prompt` | Always; guidance, not page contents. |
| `quick-replies-prompt` | Reply enhancements enabled and not WeChat. |
| `vault-routing-prompt` | `use-avibe-vault` is advertisable. |
| `harness-routing-prompt`, `harness-agents-prompt`, `projects-prompt` | Harness guidance for every Vibey Turn; roster only with enabled Agent or Bot rows; Projects only for Bots, including the empty-catalog sentence. These catalogs stay locked. |
| `project-context-prompt` | Always; project and history guidance. |
| `mcp-capabilities-prompt`, `mcp-pagination-prompt`, `mcp-catalog` **person**, `mcp-more-notice` | Enabled, healthy generated packages in scope. Only the first page's server rows form one block. Pagination and more only with a next page. |
| `skills-manual-prompt` | No advertised rows but at least one manual-only Skill. |
| `skills-catalog-heading`, `skills-pagination-prompt`, `skills-catalog` **person**, `skills-more-notice` | Advertisable resolved Skills for cwd and Project. Only the first page's rows form one block. Pagination and more only with a next page. No discovery sections for an empty list. |
| `session-title-prompt` | Web (`avibe` or `web`), not a Bot. |
| `agent-instructions` **person** | Nonempty custom instructions from the Agent record. |

For example the non-GPT Web test with quick replies, a roster and no files,
Skills, MCP or custom instructions has **12 locked spans** (2 + 2 + 1 + 7).
Counts are not a product constant. Vibey does not add the other backends'
snapshot wrappers, Codex modules, Session-start or fork-correction modules.

### Snapshot and storage compatibility

`candidate_prefix` renders only discovered sources. A fork uses the ordinary
copied snapshot and pending rules; there is no extra refresh condition.
`tests/test_vibey_system_blocks.py` pins snapshot and pending bytes from before
#5401 and detached Web, permanent Bot and truncated Project requests from rc8,
with the editor off and on. It also watches Turn SQL, including after restart.

Revision `20261213_0113` shipped in rc8. Its empty `session_prompt_overrides`
table is retired: no runtime reads or writes, still hidden from guarded SQL.
**Drop it in the next migration touching this area**, not in this change.
Neither Save nor return was enabled in rc8 and no other product path could
populate the table. Ordinary rc8 format-1 versions therefore contain no such
edits. The decoder verifies the stored bytes first, then ignores an unexpected
`overrides` key without interpreting or copying it.

## Detached editor API

Web refusals keep `code` and may add a fixed English `message` for Agents; `feature_off` and `needs_restore_points` also name the `switch` (`context-rewrite` and `restore-points`, respectively).

The manager (Owner or Member) boolean opt-in is `GET` or `PUT`
`/api/settings/experimental/context-rewrite` with `{enabled: bool}`. An absent
`state_meta` key `experimental.context_rewrite.enabled` is off. No migration,
no setting read on the Turn path. Restore points are independent of these
reads. Saving is separately release-gated below.

Use JSON `POST` under `/api/sessions/{session_id}/context-rewrite/` so that
search strings and file IDs stay out of URL logs. The Web and controller
both check Owner authority. Only active Vibey Sessions (including permanent Bots)
qualify; archived targets return `archived` before prompt assembly. The reads
select the same detached prompt and active, carry-aware history as request
preview, before provider-specific transformations. They
never consume a queue, run hooks, resolve credentials, publish a capsule,
export an artifact or call a provider. An open tool batch returns `busy`.

All three return `ok`, `base_head`, `version_id` (active base, null if none)
and `restore_points_enabled`, plus `save_enabled` (the shared Save predicate: both release constants and restore points). Send `base_head` back on later reads to detect
movement across pages, detail and preview. It binds the Session, physical
head, carry and display revisions, active base, selected prefix and route.
The controller checks the head across detached assembly. A stale read fails
with `stale_head`, not a partial merge. This is not a lock on external files.

- `list`: optional `offset` (default 0), `limit` (1–100, default 50), `query`
  (up to 256 characters, case-insensitive substring). Returns `blocks`,
  matching `count` and `next_offset` or null. Each block
  has `id`, `kind`, `locked`, `editable`, `chars`, `estimated_tokens`, and
  `preview` (first 160 characters). System rows have `locked: true`,
  `editable: false`, localized label and hint, `origin`, `source_kind` and
  `source_path`. Conversation rows use the projected lead ID,
  not a tool-call ID or position. Pinned inputs precede the `memo`, then the
  kept tail. A `tool` row owns the entire assistant and all results in call
  order, including parallel calls. Failed and aborted attempts and their
  results are never replayed and are excluded. No thinking-only row is addressable.
- `detail`: `{id}` returns system `text`, or ordered `parts`
  for a conversation unit. Only `text` parts with `editable: true` can be
  replaced. Use `edit_text` if present: a rendered file attachment suffix
  remains fixed. Memo state beyond its summary is read-only. Calls have
  name and arguments, native hosted calls only a name, images only a type.
  `result_end` separates results. No signatures, private payloads, source
  identity, media tokens, result details or hidden part indices are returned
  or searched. Treat all text and argument values as untrusted data.
- `preview-edit`: `{changes: [...]}` validates the whole proposal in memory.
  A delete is `{op: 'delete', id}`. A text replacement is `{op: 'replace',
  id, part, text}` with zero-based public `parts` index. Any system target or
  insertion anchor refuses the whole batch with `locked_block`.
  `{op: 'insert', before, role, text}` inserts before an
  original conversation unit or at the end (`before: null`), in submission
  order. Only `user` and `assistant` can be inserted. The first remaining
  message must be a nonempty user message. No splitting, duplicate edits,
  editing removed units, or implicit file reads. At most 1,024 operations,
  1 MB per text and 4 MB total (decimal UTF-8).

Preview returns `warnings` (`adjacent_role` with conversation index and role,
`assistant_reasoning_dropped` with unit ID), `tokens` and `cost_usd` (null
when unavailable). Estimate the proposed suffix from the earliest changed
conversation unit. Use the full proposed size
for price tier selection and the suffix for the fresh-minus-cached amount;
without a listed cached rate use full price. No provider cache hit is promised.
Changing only a result keeps its assistant intact. Replacing assistant text
removes that message's thinking, not call signatures. A hosted result edited
as text loses the secondary representation of the old result.

`tests/test_context_rewrite.py` exercises Owner and IPC gates, active-base
membership, privacy, order, cost, locked system rows and races.

## Fenced save

FLOOR_TAG: gh-v3.2.13rc8

`POST .../context-rewrite/save` requires exactly `{base_head, changes}`.
Owner checks precede one shared Save predicate that
requires both internal release constants, `CONTEXT_EDIT_ENABLED` and the
return gate `RESTORE_POINT_RETURN_ENABLED` (`feature_off` while either is
`False`; no instance override). It applies at read and at admission, so
reverting Return also blocks Save.
The editor setting and [restore points](vibey-restore-points.md) must both
be on; `needs_restore_points` (if the latter is off) is returned before
prompt assembly and the fence, and the transaction rechecks it. Revalidate the proposal
against the detached capture, not a client preview. The same admission fence,
non-waiting adapter lock, cancellation shield, queue hand-off and cache
invalidation as return apply. Running Turns, recovery and open calls are
`busy`; a different head is `stale_head`. Recheck target, settings, physical
head, carry and display revision under `BEGIN IMMEDIATE`.

One commit publishes the modified copy, new display rows, `context_return`
boundary, root pin, digest and `auto_before_edit` point of the
**prior** version. Both bodies count against the existing store budget. An
exception or refusal rolls back even evictions. No migration: optional private
format-1 fields, ordinary Message rows and Session metadata. No changes to
source files or to original Messages. Success returns `ok`, `base_head`,
`version_id`, `context_seq`, `saved_point_id` and `context_edited: true`.
The Session list and summary include `context_edited` only when marked; chat
copies and insertions include `edited: true`. Return restores both markers.
A fork inherits projected history, not its parent's display.

The edited base reserves new sequence positions above the previous physical
head (historical replay refusals keep their slots). Remap pins, cut, carried
memo references and winning result edits as a unit. `kept_responses` allows
synthetic assistant text amongst pinned inputs before the checkpoint. A
free-form replacement of the summary supersedes its previous mind, memo and
checkpoint, not the locked state. Tool-result changes also retire the physical
response identity because traces may copy its old results. Preserve untouched
signed payloads and the order of tool arguments. Separate private display
ranks keep inserts ordered even at equal timestamps; typed input positions
in guarded recall follow the edited context. Older unlinked traces and Turn
copies cannot prove their membership on an affected Turn. This is visibility,
not erasure: the ledger and auto-point still preserve the originals.

`tests/test_context_save.py` exercises fake Anthropic, Responses and Google
wire replay, restore, interruptions, budget rollback, forks, condensation,
chat, guarded recall and Activity. It does **not** establish that a provider
will answer after an edit.

## Release gate: Save activation (held)

`FLOOR_TAG` is the published `gh-v3.2.13rc8` (the first release with the
complete reader). **Release lead: do not merge or cut anything with
`CONTEXT_EDIT_ENABLED = True` until the merge requirements below are met.**

Verify the published wheel reads the edited base, memo, display and
recall masks, and protects active and fork roots during maintenance. A merged
commit, unpublished build, two installs of one candidate or the return floor
alone do not qualify. The edit floor cannot precede the return floor. For a
home with an edit, never roll back below the later of the two. An older binary
can expose hidden rows or collect a version still in use.
Turning the setting off does not undo a save or make that downgrade safe.

**Before merging the flip PR**, require all of the following: the floor proof,
the dormant real-provider answers recorded below (`--simulate-flip`), **both
the designer's and the owner's approval of the editor frames**, and Product's
and the release lead's clearance. Record evidence here first. The simulation
patches only `CONTEXT_EDIT_ENABLED`; a build with the shared predicate also
needs Return on to simulate Edit. Earlier historical probes are unaffected.
It does not simulate provider calls. Merging does
not ship it: the flip and enabled-matrix proofs are required before shipping,
not before cutting a candidate.

Merge #5415 (Return enabled) first. The flip sets `CONTEXT_EDIT_ENABLED = True`
in `core/handlers/context_rewrite.py` and requires Return as described above.
The compatibility epoch is unchanged. **Before shipping the enabled candidate**, require the flip proof and the enabled
matrix (Claude and GPT) on that candidate **without** `--simulate-flip`. Stop the
release if any proof is missing or the candidate fails.

- **Floor proof — pending:** rc8 must open and read a database written with an
  edit by the candidate. In a disposable guest, use the dormant candidate
  with the test-only simulation below. Open an edited fixture in the published
  `gh-v3.2.13rc8` wheel. Compare ordered displayed and model messages, edited markers,
  saved point, active version and prepared bytes against the pre-rollback cut.
  Check the old text stays out of chat, search and guarded recall. Complete a
  Turn and tick maintenance: the active base and prior point must still resolve
  to the same body hashes, even with Save off. Include a separate fixture with
  a memo; the provider matrix covers conversation only.
- **Flip proof — pending:** upgrade a fresh `gh-v3.2.13rc8` home to the enabled candidate,
  save once without simulation, use the launcher to roll back to rc8,
  repeat the floor checks, then re-upgrade and verify the resulting history.
  Rerun the matrix without simulation. Record versions, commits, wheel SHA-256s,
  ordered message IDs, boundary ID and sequence, point and version IDs, and
  recomputed body and request hashes in the private release record. Link the
  verdicts here. These rollback checks are separate from the script.
- **Editor frames — pending:** designer approval and owner approval, each
  naming the reviewed revision.

## Guest runbook: does each provider answer after Save?

Release QA only. These are billable calls. Use synthetic history, never a
normal instance, a seeded guest, the shared regression target or a real home.

Match the probe checkout to the wheel **before** creating the guest:

- **Published `3.2.13rc8` wheel:** use the script and fixtures at
  `f8732333e3e17869c3664b96b82260963219cd36` (pre-retirement). Its Save
  request contains the extra boolean required by that wheel. The filtered
  rerun (`--case`) used that script plus a reviewed backport of the
  containment check in step 5.
- **rc9 and later:** use this script from the matching candidate checkout.
  It sends only the conversation changes and base head. It refuses rc8.

1. From the clean checkout selected above, follow the [local Incus runner](../regression/README.md).
   Check `reconcile` for conflicts. Pick a **new** slug such as `edit-proof-qa01`
   and a unique hold owner. Substitute both consistently. Verify health and
   full commit after `up`. Do not reset or take over an existing guest.

   ```sh
   python3 scripts/incus_regression.py up --target worktree --slug edit-proof-qa01 --seed none
   python3 scripts/incus_regression.py hold --target worktree --slug edit-proof-qa01 --owner OWNER --reason context-rewrite-proof
   python3 scripts/incus_regression.py status --target worktree --slug edit-proof-qa01
   python3 scripts/incus_regression.py shell --target worktree --slug edit-proof-qa01
   ```

2. As the runner's unprivileged guest user, stage exactly one verified candidate
   wheel in a fresh private directory. Record and verify its SHA-256 **before**
   installing it. Use a non-editable install, not the service venv. For example,
   from that directory with `uv` available (see the [return rehearsal](vibey-restore-points.md)):

   ```sh
   umask 077
   sha256sum ./*.whl
   uv venv --python 3.12 forward
   uv pip install --python forward/bin/python ./*.whl pytest pytest-asyncio
   forward/bin/python -I -c 'from importlib.metadata import version; print(version("avibe-os"))'
   ```

   Record the distribution version. Stay in this private directory. Only the
   script and fixtures come from `/opt/avibe/source`. The probe checks runner
   metadata, hostname, live Incus identity, seed and hold. Only fixed read-only
   guest socket queries use non-interactive sudo. If unavailable, stop; never
   run the probe as root.
3. Confirm the approved HTTPS endpoint, protocol and model for each route
   with the release lead. Use direct protocol bases, including any API version
   prefix but not the operation suffix: Claude → Messages (`/messages`), GPT →
   Responses (`/responses`). Gemini (Google) is not part of this gate.
   Select reasoning-capable models. Pass `--reasoning-effort` with a supported
   `low` (default), `medium` or `high` value and record it. No aliases routing
   to a different family, fallbacks or mock endpoints.
   The release lead delivers a scoped, short-lived relay credential via
   `vibe vault run` using the private release procedure. Map it to the guest
   probe's `CONTEXT_PROOF_TOKEN` for this invocation only. QA never sees or
   types it. Do not export it in the shell or put it in arguments, URLs, guest
   configuration, logs or evidence. Never pair the guest or copy a Vault into
   it. If secure delivery is unavailable, stop. A missing or malformed token
   (`credential`, before any POST) blocks the run; it must be 12–4096 printable
   ASCII characters without spaces and absent from the command line.
4. Run once per route, in order, checking the exit code and all five rows
   **before starting another route**. Replace `ROUTE` with `claude`,
   then `gpt`; use each route's own `MODEL` and `HTTPS_BASE`. `SHA` is the
   40-character checkout commit; `VERSION` is the installed distribution version.
   This is the guest command inside the lead's delivery procedure; the exact
   credentialed command stays private. Use distinct output files per route
   and a fresh directory per mode. `--help` alone prints the argument list.

   ```sh
   umask 077
   forward/bin/python -IB /opt/avibe/source/scripts/context_rewrite_guest.py \
     --commit SHA --version VERSION --owner OWNER --simulate-flip \
     --route ROUTE --model MODEL --reasoning-effort low --base-url HTTPS_BASE >ROUTE.out 2>ROUTE.err
   echo $?
   ```

   Keep both files private. Standard output is JSON Lines: a fixture path,
   route and simulation flag first, then a `route`, `case`, `status: ANSWER`
   and `wire_sha256` per success. On failure look for `status: STOP`, `stage`
   and, if known, `case`. Early refusals have no fixture. The probe suppresses
   diagnostics on stderr; treat unexpected output as a failure. With `--case`,
   the final line is not JSON: `filtered cases=<list>`. That run is not a full
   matrix.

   Each invocation creates a private fixture under `/tmp` and five independent
   Sessions. `--simulate-flip` (dormant only) first verifies the shipped refusal, then patches
   only the in-process Save handler for the single save in each case. Omit it
   for the enabled candidate. Neither the wheel nor a service is changed.
   The probe lists, inspects, previews and saves, checks the automatic point,
   original rows, masks and reloaded projection, then sends **that history**
   through the installed provider adapter with a synthetic prompt. No live
   tools, agent dispatch, product prompt or gateway is under test. Two extra
   calls seed history. The assistant case requires a signed reply that stays
   intact beside the edited message. The tool case requests one native call,
   never executes it, and edits its canned result. Any returned signatures
   must survive storage and replay. That makes seven POSTs per route.
5. **Pass:** exit zero, five `ANSWER` rows and confirmation by the release
   lead from provider or relay logs that all seven POSTs reached the agreed
   model. Record the confirmation per route; argument labels are not evidence.
   Each `ANSWER` requires one completed edited POST with `stop_reason == "stop"`.
   This **containment** rule is what counts. An earlier probe required the bare
   nonce to match the whole answer (**strict**).
   The visible answer must contain the random code (nonce), omit the pre-edit
   marker and be at most 512 characters including whitespace. Thinking does
   not count. Prose around the code is fine: the fresh code appears exactly
   once on the wire, only in the post-edit history, never in the question.
   In the deletion case, the code survives in an earlier message after the
   conflicting later code is removed. The other edits insert or replace it.
   HTTP success, a preview, empty text, another tool call, a wrong answer or
   a refusal never counts. The edited assistant message's synthetic reasoning
   and signature must disappear. The final wire must contain no retired or
   private marker. An unreachable provider, timeout (120 s overall per call), HTTP
   error or redirect is a `STOP`, never a skip. The two setup calls run at
   `seed`; each edited POST runs at `answer`.
6. **Stop on damage or any failure.** A `STOP`, missing row, nonzero exit,
   unexpected mutation or uncertain route blocks the flip. Keep prior answers
   in the record and mark unattempted cells `not run`. Do not retry, switch
   endpoints, advance to another route or repair the fixture. A new attempt
   requires the lead's approval, a new slug and a new fixture. Keep the guest
   held and report stage, case, exit code and private fixture path if available.
   Keep all bodies, signatures, logs and databases private. After evidence
   is accepted, check the hold, release it and delete only this disposable
   worktree using the runner. Confirm deletion with `reconcile`.

### Outcome record

Copy this header into the **private** release record for each route and mode.
Keep full wire digests and the evidence files there. Never paste requests,
answers, private paths or provider logs into this plan.

| Mode | UTC date / operator | Commit / wheel version / SHA-256 | Route / model / protocol / effort | Exit | Evidence files / fixture | Serving route confirmed by / reference |
| --- | --- | --- | --- | --- | --- | --- |
| pending | pending | pending | pending | pending | pending | pending |

In the public table record only `ANSWER` with the first 12 hex digits of the
edited wire SHA-256, `STOP` with its stage, or `not run`. Dormant uses
`--simulate-flip`; enabled omits it. Both require real providers. Gemini is
**not shown**: the relay has no Google-native route. Gemini is excluded from this
gate; the first edited context in a Gemini Session is its first real run.

Dormant results below are mixed, not one clean sweep. GPT: all five cases
strict. Claude: delete-middle passed strict; the strict probe then stopped at
edit-assistant. The four remaining cases (including edit-assistant) later
passed containment in a separately approved filtered rerun.

| Saved change | Dormant Claude | Dormant GPT | Enabled Claude | Enabled GPT |
| --- | --- | --- | --- | --- |
| Delete a middle unit | ANSWER `28c930d661a0` | ANSWER `c3a306ed964a` | pending | pending |
| Edit assistant text; drop reasoning | STOP at answer, then ANSWER `3770c8612be8` | ANSWER `05020a059e60` | pending | pending |
| Insert the first user message | ANSWER `ae56911b7688` | ANSWER `48644a4fabcc` | pending | pending |
| Insert adjacent assistant messages | ANSWER `2351800bb8f7` | ANSWER `3a1867f03e91` | pending | pending |
| Edit the result of a tool pair | ANSWER `b7b7cf816a4a` | ANSWER `dfa40fb0a2f6` | pending | pending |
