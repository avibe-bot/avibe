# OpenCode 2.x upgrade

Keep one OpenCode backend across Web and IM. A CLI upgrade should preserve
the public Session, its native history, the selected model and the ability to
steer, stop and fork. The reference upgrade is 1.19.6 to 2.0.32. Other builds
need their own compatibility checks.

## Runtime and project ownership

[The controller](../../core/controller.py) owns one loopback server per
[generation](../../modules/agents/opencode/server.py). Select the native HTTP
client from the binary version and retain that protocol on adoption and Web
leases. Confirm listener ownership before authentication. V2 checks authenticated
JSON from `/api/info`. HTML from a legacy endpoint proves nothing. Bound startup
retries and reject conflicting versions. Never switch protocols after a write.

[The V2 client](../../modules/agents/opencode/v2_client.py) initializes the
project separately from server readiness. Pass `location.directory` on creation
and check canonical paths on location, resume, picker and both sides of a fork.
A symlink may name the same project. A missing or different path cannot prove
ownership. Keep server authentication scoped to the generation and separate
from provider and Hub credentials.

Require the [managed plugin](../../modules/agents/opencode/v2_plugin.js) for
the current generation and directory before dispatch or managed Direct options.
Bind tool execution to its caller, resolving child sessions through their
parents. Refuse an unproved remote shell binding. Preserve tool restrictions,
skills, attachments and managed MCP. Normalize V2 shell and question events for
both live and restored polling.

## Migration and model routing

OpenCode owns the [native migration](https://opencode.ai/docs/migrate-v1/) of
configuration, logins and history. Wait for it within the startup budget.
[Session continuity](../../modules/agents/opencode/session.py) checks the
native ID and durable message checkpoint before continuation, fork or recovery.
Preserve inaccessible or stale history and explain how to reopen it. A V1
copy can contain the same Session ID while missing later V2 replies. There is
no downgrade synchronization, automatic history merge or silent fresh start.

[Model Hub import](../../core/handlers/model_hub/migration.py) requires separate
user consent. Native migration grants no permission to import a provider into
Hub or to change routing. Avibe selects the agent, model and effort explicitly,
including when clearing a previous effort on a reused Session.

- **Direct.** Reconcile provider, integration and connection data. Exclude
  internal Hub providers and distinguish public access from an authenticated
  login. Check [picker inventory](../../modules/agents/opencode/picker_inventory.py)
  against the actual project. Scope native login cleanup strictly to exact-ID
  credentials (`cred.integration_id == provider_id`) with one final strict
  [credential metadata](../../modules/agents/opencode/credentials.py) post-check;
  disconnecting an alias removes only its own config and leaves another
  provider's login untouched. Forward declared OAuth answers, commit
  replacement settings before retiring an old same-ID login, surface partial
  cleanup, and refuse conflicting destination and credential changes in the
  shared preflight. Restore the pre-upgrade (`b3d167deb`) Hub test notice and
  link and ordinary save feedback for both built-in and custom providers. Drop
  the special login removal success message and Hub-owned probe detail. Preserve
  ownership errors, reauthentication routing, failure details, restart and
  catalog results, and authentication safeguards for both CLI versions. Warn
  when a custom provider save succeeds but refresh fails or waits for the next
  start.
- **Migration.** Restore the same grouped consent in setup cards and Settings.
  Both submit every importable row of each selected group. Offer a single
  eligible V1 or V2 grant by default. Coalesce exact matches by provider,
  protocol, full destination, key and auth scheme. When V1 and V2 grants for
  a provider disagree, keep them native and preserve their keys, addresses
  and references even when cleaning an independent import. A keyless V2 URL
  cannot borrow V1 auth. Reject hidden or stale IDs and incomplete groups.
  Keep destinations and section provenance internal. Validate real targets
  and reject embedded credentials without generating URL previews. Omit
  row-level confirmation and preview metadata from scans, including pending
  `gh-v3.2.13rc13` journals. Project those records without rewriting them.
  Conflicts carry no endpoint note when a shared assignment blocks a group.
  Verify both surfaces and scan/apply with and without cleanup (MH-MIG-003,
  MH-MIG-004, MH-MIG-005). This standalone restoration supersedes the UI
  changes in #5498 and #5531. Runtime and config behavior stay unchanged.
- **Model settings.** Resolve adapters independently in V1 and V2 config.
  Preserve explicit adapter choices, provider-specific variants, Claude thinking
  budgets and disabled effort. Apply edits without rewriting unrelated settings.
- **Hub.** The [runtime router](../../modules/agents/model_hub.py) owns source
  selection and route identity. The V2 plugin checks the projected model and
  final loopback destination, sets permitted headers and the wire model, and
  blocks WebSocket bypass. Cover auxiliary and child requests. A failed Hub
  route must never fall back to Direct.

**Configuration upgrade contract.** OpenCode 2.0.32 reads 1.19.6 config and
imports legacy logins once. Leave both files in place. In Direct mode, read
config sections, custom providers, API keys, and V1/V2 credential metadata via
one shared `read_opencode_native_state` snapshot (`vibe/opencode_config.py`)
backed by `modules/agents/opencode/credentials.py`, without offline
cross-project alias scanning. Keep namespace-specific writes and strict picker
checks. Hub import inspects both original sections separately to bind each key,
destination and cleanup to the consented group. Never use the merged menu view
to migrate a login or choose a Hub destination.

Verify both JSON orders, V1-only, V2-only, unknown and offline cases. Compare
file hashes, effective logins (including NULL and zero flags), wire destinations,
credentials and variants with both CLIs on loopback. Route permission updates
through atomic full-JSON `_write_opencode_config` (refusing malformed existing
configs), while keeping targeted JSONC member helpers for MCP hub edits. Verify
that explicit replacement still retires the old same-ID login after persistence
and that public scans disclose no destination or embedded credential.

[URL-only edits](https://github.com/avibe-bot/avibe/pull/5539#issuecomment-7729054561)
must preserve a distinct V1 sign-in. A real 1.19.6 server used the config key
after a URL change, but a fresh 2.0.32 import sent the other login to that new
address. On confirmed V1 with both a config key and a different native login,
refuse moving or clearing the destination without an explicit key before any
write or restart. Check both save routes, unchanged destinations, legacy-only
moves and explicit replacement. Preserve V2 and unknown-version behavior.

[Mixed provider edits](https://github.com/avibe-bot/avibe/pull/5539#issuecomment-7730138555)
must inspect each raw destination and key that the writer would touch. The
merged display can hide a different V1 destination or key. Without an explicit
key, refuse an address change or clear when the sections disagree. Do this
before catalog access, writes, login cleanup or restart in both editors.
When all addresses already match, preserve each key and the login. Exercise
both section orders, absent and distinct logins, matching V2 credentials,
aligned edits and explicit replacement with the existing safeguards.

## Fork boundaries

Freeze the settled prefix when the fork is requested. On V2 retain the last
idle marker and use its successor as the exclusive cut, even after queued work
starts. A missing saved marker invalidates the cut. Only an unbounded fork of
a verified empty source may create an empty child. For V1 use the original
start part and poll evidence to avoid splitting a steered turn. Imported
history without idle markers needs the available older evidence. Repair
wrapped ordering only for known versions before 1.18.15. Stop must follow
the repaired session. See [native history reads](../../modules/agents/native_sessions/opencode.py).

## Turn recovery and Stop

[The agent](../../modules/agents/opencode/agent.py) persists poll ownership,
attempt and baseline before sending. Keep the baseline separate from the
latest continuity checkpoint. Await SQLite work off the controller loop and
finish outstanding writes before releasing ownership. The
[poller](../../modules/agents/opencode/poll_loop.py) distinguishes input
acceptance, a terminal answer and delivery.

- Reattach to owned live work. After a lost steer acknowledgement, check the
  relevant V2 inbox and fresh history before closing on an earlier answer.
  Discard reads overtaken by another steer. Keep network reads outside the
  poll state lock and bound reconciliation failures.
- After process loss, use an idle replacement for read-only settlement.
  Check complete history and inbox evidence. Deliver a completed result once,
  report interrupted work without replay, and return proven unwritten input
  to existing delivery handling. Preserve uncertain attempts. Record inbox
  cancellation intent before deletion and recheck for consumption afterward.
- Serialize Stop with dispatch. Confirm native interruption before reporting
  success. Keep monitoring a refused stop and preserve natural completion.
  Recheck ownership before retrying failed poll cleanup so a successor survives.

### One-way upgrade recovery by attempt

Use one durable attempt per native batch. On verified 1.19.6, send the
message and text part IDs in one request and record the intended format
before dispatch. Keep older, unknown and V2 payloads unchanged. A snapshot
records intent only. An inbox receipt proves acceptance, never completion.

Match only unique user identities in the same directory and native session
after the saved boundary. Recover old part-only IDs through indexed, read-only
lookups on a worker including committed WAL data. Never reconstruct attachments
or infer identity from rendered text, line endings or handoff markers.
Require complete migration, inbox and history, idle replacement and unchanged
ownership before settling. An absent mapping alone cannot prove non-delivery.
Retry transient failures. When evidence is permanently missing or conflicting,
retain the original input and unknown outcome, deliver one notice and release
the turn without automatic replay.

After restart, expose unconfirmed typed steers with their text and files in
the existing queue. They can be dismissed or explicitly resent without
blocking later inputs. Preserve the original reply when an accepted V1
follow-up has no publication evidence. Settle the reply before attempting a
best-effort warning. A refused warning cannot block later messages. If the
status read after the reply fails, attempt the warning before deferring cleanup.
The retry may find a terminal turn and only remove its poll. Web notifications
require a saved message for acknowledgement. The local ID still identifies the
stream. On IM, a platform ID remains sufficient if the local mirror fails.
A failed baseline permits requeue only after a dead writer, idle replacement,
complete empty history and inbox, and a fresh check of ownership and receipts.
The restart sweep’s placeholder carries no native evidence. A failed status
read defers only that poll and lets the rest of the batch proceed.

Exercise zero, one and two identical inputs, merged batches, missing tables,
locks, lost receipts, interrupted streams, repeated restore and successor
ownership. Count model calls and visible replies and verify the next turn.

## Acceptance and limits

Use isolated homes, synthetic credentials and loopback endpoints. Count native
calls, visible results and settlements separately. Verify the next turn works.
The reference binaries have been exercised locally. Fixture coverage alone
does not establish behavior on other operating systems, live accounts or IM.

| Boundary | Regression evidence |
| --- | --- |
| Version, project, plugin and child attribution | [HTTP client](../../tests/test_opencode_v2_client.py) and [scope](../../tests/test_opencode_v2_scope_safety.py) |
| Direct, OAuth, aliases and Hub consent | [Provider tests](../../tests/test_opencode_v2_providers_auth.py), [AUTH-SETUP-944](../../tests/scenarios/auth_setup/catalog.yaml) and [Hub migration](../../tests/test_model_hub_legacy_opencode_migration.py) |
| Variants, reused sessions and delayed forks | [Reasoning variants](../../tests/test_opencode_reasoning_variants.py), [session manager](../../tests/test_opencode_session_manager.py) and [fork tests](../../tests/test_session_fork.py) |
| Lost acknowledgements, interrupted streams, restart, SQLite contention and Stop | [Recovery](../../tests/test_opencode_v2_recovery_f3_f6.py), [restore](../../tests/test_opencode_restore_polls.py), [Stop](../../tests/test_opencode_stop_receipt.py) and [MESSAGE-DELIVERY-334](../../tests/scenarios/message_delivery/catalog.yaml) |
