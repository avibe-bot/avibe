# Vibey restore points

A sequence number cannot preserve an old projection: carry can change and online
SQLite slimming can remove thinking signatures in place. Save a private copy at
an idle, settled boundary, without writing a preview cache or running a Turn.

## Format 1 and ownership

- SHA-256 of uncompressed UTF-8 JSON, not a provider request. Preserve ordered
  message fields (including tool argument order), using the transcript codec.
  Store effective units in projection order, each response with **all** results
  in call order. Include the complete current compaction payload (the earlier
  history summary shown as 「更早内容的摘要」: memo, mind, now, files,
  Skills, state, pins, cut), original row identities and sequences, typed input
  text and type, the winning loop-state and effective edit events,
  result details and timestamps used by Skill carry, and response-row hosted
  rendering facts (including signed-successor omission evidence). Remap these
  row references with the calls/results, not independently.
  Optional `rewrite` records edited display ranks, effective positions and
  affected Turns; see [context rewriting](vibey-context-rewrite.md) for its
  separate release gate and reader floor. Include the Session's Web
  transcript IDs, including visible pre-compaction history, not the queue.
- Signed/redacted thinking, native IDs, origin and hosted records are private.
  Tool payloads are hydrated before copying. Keep image tokens and registrations
  backed by the existing immutable, registered content-addressed snapshots;
  never bypass revocation. No duplicate external files. The online slim job
  edits transcript rows only. Versions live independently in `vibe.sqlite` and
  are included in its backups. No point API returns a context body.
- Do not freeze model choice, effort, permissions, system/tool snapshot, cwd,
  files, Show Pages, jobs, Tasks, Watches, billing, deliveries, queue, usage
  anchors or cache state. Session replay refusals remain live. Historical
  assistant origin and usage are message facts, not new work or charges.

## Delivery and validation

1. Default-off manager (Owner or Member) API and storage only. Save under the admission fence and
   non-waiting adapter lock. Check the physical head and carry under the writer.
   Limit labels to 20 per Session and stored payloads plus a label allowance to
   300 MB instance-wide. Only evict oldest automatic labels. Disabling access
   retains points; hard-delete and orphan cleanup still release abandoned data.
   Verify downgrade,
   deduplication, cleanup, fail-closed reads and identical dry wire bytes both
   without points and after a round trip. Existing projection tests cannot
   detect a lossy copy, a leaked private block, or a dangling label.
2. **Return engine only** (no public route or IPC action): acquire a durable version root for every referencing
   return/fork independently of labels. Atomically save the present if needed
   and append a context-only boundary. Resolve that base before projection,
   recovery, preview, fork and compaction; remap logical IDs, sequences, pins,
   memo and edit dependencies together, retaining the physical allocation head.
   Never execute historical tools. Reapply current adapter admission and refusal
   rules. Invalidate environment deltas, digest, occupancy and usage anchors;
   restrict the memo's typed sources. No physical truncation or Bot reset hint.
3. Only enable the action after search, earlier-record and Web reads share the
   saved membership plus the new suffix. Require the Bot round-trip and
   the below-floor destructive-risk probe on a disposable guest.

## Return engine invariants

- Resolve the newest `context_return` **within each ancestor's frozen cut**
  before reading rows, checkpoints or carry edges. Replace, never concatenate,
  the prefix. The dependency mapping is the identity: a copy comes from this
  Session's own past, so every original seq is unique and below the return;
  pinned inputs, result edits, hosted omissions and memo numbers still match.
  The boundary itself retains the physical head even for an empty version.
  Only replay refusals cross it. Reject new pre-boundary historical cuts rather
  than treating a hole in the active graph as a physical history request.
- One indexed root per returned Session or inheriting fork, installed in the
  writer transaction. A later switch replaces just that Session's root. An
  old event is a record, not a lifetime pin: only live roots (including archived
  Sessions and descendants) and point labels retain a body. Deleting the last
  label cannot invalidate a fork. Slimming never rewrites immutable copies;
  both the planner and its writer skip signature stripping for returned Sessions and
  their direct fork sources, even when archived. Ordinary unreturned copies
  can still be slimmed; each point has private hydrated units. Trace/audit
  expiry never selects context events. Hard-delete releases the Session's
  root and labels, not another Session's root. A referenced message-less
  ancestor is archived instead. Message IDs and their insertion epochs have
  message lifetime, not label lifetime.
- `context_message_epochs` records the local return event for later inserts
  (including notices, promotions and accepted inputs). Use local display IDs
  plus that epoch or a higher physical seq; never rely on message timestamps,
  rowid, client metadata or the queued delivery's submission time. A fork's
  context can inherit its source; its Web messages are still its own. During
  enabled writes, `context_display_heads` advances on inserts and promotions
  even if the row count and context sequence do not change. Check this revision
  and the setting revision under the writer, not a scan of previous messages.
  Neither revision is part of content identity. Epochs keep working with
  writes disabled. Pre-migration Delivery writers need neither table.
  B1 uses this only on recapture/preview. Display and recall enforcement
  must land together before the first callable return.
- For defaults, API `label: null` means render `kind` and `created_at` in
  the reader's language and time zone. `label_params.target` captures the
  target kind, custom label (if any) and creation time; `target_params` holds
  one more target descriptor for a nested automatic name. Deeper names are
  abbreviated by time. Custom labels cannot contain a newline, so storage
  reserves JSON starting with a newline for structured defaults. The Web
  catalog owns all three localized defaults, not the backend catalog.
- A settled, idle return saves the present at most once and appends the switch
  in a single transaction. Invalidate in-memory state under admission after
  commit, then release admission and resume the queue even on failure. A
  crash exposes either whole state. New
  tests must exercise rollback and cold restart, pre/post-switch forks, nested
  condensing and cap pressure, queued arrivals and the actual detached wire,
  not just the version codec. The ordinary on/off master differential remains
  the no-boundary guard.

## B1 isolated guest gate

On a disposable Incus regression guest with this exact checkout and test
requirements installed, run from the checkout root in its own virtual environment
(no running instance, real account, production home or model credentials needed):

```sh
git rev-parse HEAD
python -m pytest -q tests/test_context_return.py tests/test_restore_points.py tests/test_bot_conversation_reset.py
```

Include the SHA and pytest summary in the lane report. Require exit code 0
and no failures, errors or skipped tests in the summary.
This runs real SQLite migrations, fork reservation, maintenance and a
permanent Bot Session against deterministic fake providers. In particular,
interrupting the auto-save after event insertion must leave the old head,
labels and roots unchanged on reopen. On success, nested returns and a new
condensing must preserve the chosen units; the queued input must run against
the winning state. Detached wire bytes must match on all three protocols;
no return operation can be dispatched on B1. This is not the B2 end-to-end gate.

## Conversation reads and the return route (B2–B3)

Web refusals keep `code` and may add a fixed English `message` for Agents; `feature_off` also names the `switch` (`restore-points`).

`POST /api/sessions/{session_id}/restore-points/return` accepts only
`{"point_id":"…","save_present":true}` (or an explicit `false`). It uses the
same Member-floor (Owner or Member), Experimental and Vibey checks as create. The Web handler and the
controller both check the **same** literal in `core/handlers/restore_points.py`.
With it off, even an Owner or Member with Experimental on gets `feature_off`. With it
on, the response identifies the chosen point, the optional automatic point,
the new physical sequence and updated summaries. Neither response has bodies.

The writer never removes an old message to hide it. A conversation read pins
one SQLite snapshot, looks up the Session's latest local return and admits a
message if its ID is in that version's display set, its sequence is higher or
its insertion belongs to that return. The latter includes new display-only
rows, regardless of clocks. This is also the membership used to save again.
Apply it before paging, centering, unread jumps and both search paths, not
just to a final page of hits. The physical search index does not change.
Inherited context is not a fork's local message list.

- **No Agent/Owner distinction for recall.** Shell identity, CLI environment
  and even local Owner authority do not prove a human is asking. Every
  `vibe data query` gets the mask for every returned Session, including the
  example emitted by `earlier_record`. Connection-local views project
  `messages`, `transcript`, `turns`, digests and linked ledger rows. A Turn's
  dispatch requires its accepted initial Delivery's message. A saved model
  input such as `agent_initiated` can anchor a Turn without creating a Chat
  bubble. SQL recall includes saved model input and response IDs too. Linked
  Show annotations follow the message; Session parentage uses only the origin
  Run's lineage columns, even when that Run has no Delivery. Raw pre-return
  events (which can differ from the frozen copy) and unsequenced
  traces are not exposed for returned Sessions. Direct physical reads of the
  covered tables, blobs and search index are refused while roots exist. Only
  fixed internal cache accounting reads physical observations, never a caller's
  query. Returning does not undo usage or change access to other resources.
- Memo input IDs come from the resolved runtime, **not** a second scan of the
  Session. Saved units include their typed provenance; the host only fills
  missing inputs. Filtering that host by a parent's *current* display set
  would incorrectly remove inputs from forks made before the parent returned.
- Activity is part of Chat (B2.1, required before B3). Its summary and detail
  follow the same returned Turns as the conversation. Discarded groups vanish
  from both reads; the stored rows remain available on return to another point.
  Condensing shortens model input, not Activity. For original-branch points
  (including released format 1), the checkpoint's `first_kept_seq` proves
  the folded prefix for hidden assistant responses and internal Turn starts.
  Never extend that range across a local return or use editor positions as
  physical cuts. New versions add `activity` IDs only for otherwise unproven
  hidden rows, `rewrite.removed` for retired originals and `activity_events`
  for unsequenced trace IDs (even an empty set excludes late aliases). These
  private keys change neither the model nor Chat/search/SQL membership.
  Trace ownership still applies; old points without event IDs rely on ownership
  alone. Existing retention still applies. Check full summary and each expansion
  on both returns, not just Chat rows and detached request bytes.
- This is conversation projection, not data erasure or a sandbox for a local
  shell. It does not roll back Inbox notifications, work records, delivery,
  files, tools or independent copies. Turning the setting off does not remove
  the mask.

## ROLLBACK FLOOR

FLOOR_TAG: gh-v3.2.13rc8

The published floor (`005ed6fd27d9d186856cbbef0e62b6855e1ea16e`) includes
B1, B2 and B2.1. It reads existing returns but refuses new ones. **Release
lane: do not cut a flip candidate if the field is missing, the tag does not
exist or it does not resolve to this published commit.** No epoch change.

B3 ships only in a later release. `RESTORE_POINT_RETURN_ENABLED = True`
still requires the default-off Experimental setting. Owner bootstrap and the
point list signal `return_available` only when both are on. The separate UI
change owns the rollback sentence beside the Settings → Experimental switch
(`settings.experimental.restorePoints.description`).

Never roll back below the floor once a return exists. A pre-B1 binary ignores
or cannot decode `context_return`, lacks the mask and may collect referenced
versions. In particular, `gh-v3.2.13rc7` has the 4-A maintenance sweep:
it checks labels only and **can delete an active unlabelled version**. This
is a known destructive path from code inspection, not a supported reader
or a test to try on a real home. B1 protects roots but has no display/recall
mask. Disabling the
feature does not undo a return or make such a downgrade safe. Maintenance
must always count active and fork roots, even without labels or with writes off.

Release lane proofs (record each version, commit SHA, wheel SHA-256, message
IDs, return event ID and sequence, version IDs and recomputed body hashes):

1. **Floor.** Open the candidate DB **with a return event** in published
   rc8. The Session must show the restored messages and prepare the same
   request bytes. A new return must fail with `feature_off`, but one new Turn
   must send the restored context plus its input, never the discarded Turn,
   and finish. Maintenance must preserve the root, version IDs and hashes.
2. **Flip.** Upgrade an rc8 home to the enabled candidate, return once, then
   use the launcher to roll back to rc8. Require the floor proof above and
   a successful re-upgrade with the accepted suffix intact. The 3.2.12 probe
   refused a Turn with zero provider requests and recovered on re-upgrade;
   that refusal is **not** a pass for rc8.
3. **Below floor (unsupported).** Follow steps 2 and 4 below, separately
   for `stable` (3.2.12) and `rc6`. Save, add a distinct Turn and return once
   with the default save. On launcher rollback record:
   - compatible open or refusal and the visible conversation;
   - what the new Turn sends or why it fails (an unknown event may prevent
     any send, even if the conversation shows abandoned messages);
   - all inserts, rewrites and deletions, including maintenance and slimming;
   - after re-upgrade, the original records, versions, active base and suffix,
     and the next Turn. Apply the stop rules in step 5. Never use a real home.

## Disposable guest runbook

1. Use the local regression runner on a fresh **worktree** target at the
   exact reviewed SHA, `--seed none`; check ownership and hold it per
   [the regression guide](../regression/README.md). Never use master, a real
   home, a paired account, real provider credentials or the installed service.
   Keep the proof inside the guest. Use Linux, Python 3.12+ without `-O`,
   `git`, and separate non-editable installs with matching source trees.
   First run the B1 pytest command above on this checkout. It includes
   `test_fork_cuts_outlive_returns_and_last_label_gc` and
   `test_slim_and_retention_cannot_break_active_suffix`: deletion of the last
   label, fork roots and an archived Session with a real signature eligible
   for slimming without root protection. The installed-wheel cases below
   deliberately keep both labels; they are not proof of these edge cases.
2. Record the commit/tag and SHA-256 of every wheel. Use the normal candidate
   wheel from this head for `forward`, the published rc8 wheel for `reader`,
   and verified published wheels for `v3.2.12` and `gh-v3.2.13rc6`. Example for each:

   ```sh
   uv venv --python 3.12 /proof/forward
   uv pip install --python /proof/forward/bin/python /proof/wheels/forward/*.whl pytest pytest-asyncio
   /proof/forward/bin/python -I -c 'import importlib.metadata as m; print(m.version("avibe-os"))'
   ```

   Substitute the reported distribution version for `VERSION` below. The
   source directories supply the matching `tests/` and release probe only.
   Run this head's script from its checkout. Each invocation creates a new
   private fixture in `/tmp`, retains it for diagnosis, and accepts no home
   or service address. Use a private output directory. Give the lead the
   paths to both logs per case, exit codes, `guest.evidence` paths and wheel
   hashes. Do not publish raw logs or fixtures.

   ```sh
   umask 077
   python3 scripts/restore_point_guest.py roundtrip \
     --forward /proof/forward /src/head VERSION >roundtrip.out 2>roundtrip.err; echo $?
   python3 scripts/restore_point_guest.py floor \
     --forward /proof/forward /src/head VERSION --reader /proof/reader /src/rc8 3.2.13rc8 >floor.out 2>floor.err; echo $?
   python3 scripts/restore_point_guest.py stable \
     --forward /proof/forward /src/head VERSION --reader /proof/stable /src/stable 3.2.12 >stable.out 2>stable.err; echo $?
   python3 scripts/restore_point_guest.py rc6 \
     --forward /proof/forward /src/head VERSION --reader /proof/rc6 /src/rc6 3.2.13rc6 >rc6.out 2>rc6.err; echo $?
   ```

   `floor` exercises both release proofs. Never pass `--simulate-flip` for
   the enabled candidate. That test-only worker patch is for a pre-flip
   rehearsal on a dormant wheel, not evidence of the shipped default.
3. **Round trip.** The fixture uses the main Bot's permanent `ses_main`, real
   Delivery claim and Vibey adapter, a scripted model, test tool and Turn
   owner, Web test client and in-process controller ASGI. No network sends.
   Force real condensing and check the typed input in the stored memo. Save
   A, add the distinct beta Turn (B), preview, return to A with the default
   tick, then to the automatic B. At each cut fetch `/messages` and the Owner
   `/internal/debug/request/preview` at the physical head. Compare complete
   ordered IDs, types and text and the private prepared **bytes**, not merely
   counts or token estimates. From A to B, require unique IDs, every A row
   unchanged in the same relative order, and exactly the beta input and answer
   as new rows. Web order uses wall-clock timestamps, so new rows can appear
   between saved rows. Each return must exactly reproduce its own saved list
   and bytes. Beta must vanish then reappear, and the second return must
   create no duplicate. Verify printed lengths and hashes; do not
   publish the private request files. In the output `A` and `returned A`
   have `earlier-alpha`; `B` and `returned B` also have `abandoned-beta`.
   Separately verify Activity with activity-producing Turns: at each cut,
   compare groups with Chat, expand every listed group (HTTP 200) and check
   the discarded group is absent from both reads until restored.
4. **Rollbacks.** Seed a permanent Bot home in the reader. Use the atomic
   launcher selection for each generation, an isolated interpreter, service
   registry preparation and an actual launcher CLI read. Run through the
   **first** return only. Repoint to the reader, record version, revision,
   event/sequence, roots, hashes, displayed markers, detached preview and
   every request reaching the scripted provider (or terminal refusal and
   request count). Run retention with a synthetic 2099 clock and one-day
   cutoff, version maintenance where available and online slimming. Expect
   expiration of unsequenced tool-call traces, not model events. Repoint
   forward, inspect again, run another Turn and
   repeat maintenance. Check the per-table/row/column deltas, including
   startup and CLI effects. Inspect unexpected changes even on exit zero.
5. **Pass** requires exit zero and a final `passed` line for **all four**
   cases (`roundtrip`, `floor`, `stable`, `rc6`). An `unsupported` rollback
   on stable or rc6 still requires the re-upgrade and final `passed` line.
   Require intact old records, the root, both decodable versions and a working
   restored A plus the accepted suffix on upgrade, never beta. At an unchanged
   head require A's exact ordered list and prepared bytes. With a suffix, keep
   A's rows in relative order and admit only the recorded suffix IDs as new
   rows. The floor must open, refuse a new return, show A, send A plus the
   new input, and keep that history through maintenance. Below-floor display
   or send may differ: record exactly what
   happened, including a known incompatible open or an unknown-event refusal
   before send. A refusal is not evidence that beta was sent. A missing proof,
   unexplained refusal, lost root, hash mismatch or incorrect upgraded request
   **stops the gate**. So does any update or deletion of an existing row in
   `messages`, `agent_events`, `session_turns`, `message_deliveries`,
   `restore_points`, `context_versions`, `context_roots`, `context_message_epochs`
   or `payload_blobs`, except deletion of expired unsequenced `tool_call`
   traces reported as `expired_tool_trace`. Stop, keep the fixture private and intact, and report
   the evidence path to the lead. Do not edit rows or retry on a real instance.
   If damage is confirmed, document it here before proceeding. Once evidence
   is accepted, release and delete only this temporary target via the runner.
