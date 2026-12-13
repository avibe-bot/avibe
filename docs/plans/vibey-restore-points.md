# Vibey restore points

A sequence number cannot preserve an old projection: carry can change and online
SQLite slimming can remove thinking signatures in place. Save a private copy at
an idle, settled boundary, without publishing a preview capsule or running a Turn.

## Format 1 and ownership

- SHA-256 of uncompressed UTF-8 JSON, not a provider request. Preserve ordered
  message fields (including tool argument order), using the transcript codec.
  Store effective units in projection order, each response with **all** results
  in call order. Include original row identities and sequences, typed input text
  and type, the complete current compaction payload (memo, mind, now, files,
  Skills, state, pins, cut), the winning loop-state and effective edit events,
  result details and timestamps used by Skill carry, and response-row hosted
  rendering facts (including signed-successor omission evidence). Remap these
  row references with the calls/results, not independently. There are no
  separate Session prompt edits today. Include the Session's Web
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

1. Default-off owner API and storage only. Save under the admission fence and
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
  abbreviated by time. Custom labels still round-trip as text; LF-prefixed
  JSON is reserved in storage and cannot be supplied by rename. The Web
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
requirements installed, run from the checkout root (no running instance,
real account, production home or model credentials needed):

```sh
git rev-parse HEAD
python -m pytest -q tests/test_context_return.py tests/test_restore_points.py tests/test_bot_conversation_reset.py
```

Record the SHA and test summary. Require zero failures, errors or skips.
This runs real SQLite migrations, fork reservation, maintenance and a
permanent Bot Session against deterministic fake providers. In particular,
interrupting the auto-save after event insertion must leave the old head,
labels and roots unchanged on reopen. On success, nested returns and a new
condensing must preserve the chosen units; the queued input must run against
the winning state. Detached wire bytes must match on all three protocols;
no return operation can be dispatched. This is not the B2 end-to-end gate.

## Conversation reads and the dormant route (B2)

`POST /api/sessions/{session_id}/restore-points/return` accepts only
`{"point_id":"…","save_present":true}` (or an explicit `false`). It uses the
same Owner, Experimental and Vibey checks as create. The Web handler and the
controller both check the **same** literal in `core/handlers/restore_points.py`.
With it off, even an Owner with Experimental on gets `feature_off`. With it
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
  dispatch requires its accepted initial Delivery's visible Message. Raw
  pre-return events (which can differ from the frozen copy) and unsequenced
  traces are not exposed for returned Sessions. Direct physical reads of the
  covered tables, blobs and search index are refused while roots exist. Only
  fixed internal cache accounting reads physical observations, never a caller's
  query. Returning does not undo usage or change access to other resources.
- Memo input IDs come from the resolved runtime, **not** a second scan of the
  Session. Saved units include their typed provenance; the host only fills
  missing inputs. Filtering that host by a parent's *current* display set
  would incorrectly remove inputs from forks made before the parent returned.
- This is conversation projection, not data erasure or a sandbox for a local
  shell. It does not roll back Inbox notifications, Activity, work records,
  delivery, files, tools or independent copies. Turning the setting off does
  not remove the mask.

## ROLLBACK FLOOR

FLOOR_TAG: TBD

The floor is the **first published release containing both B1 and B2**
(an RC counts). B1 has no callable return. B2 must read and mask returned
Sessions, but refuses writes with `feature_off` behind the internal constant
`RESTORE_POINT_RETURN_ENABLED = False`, independent of the Experimental setting.
Exercise the enabled path only on a test guest. The one-line B3 flip may ship
only in a **later** release; before cutting its candidate, replace TBD above
with an existing floor tag. No compatibility epoch change.

Never roll back below the floor once a return exists. A pre-B1 binary ignores
or cannot decode `context_return`, lacks the mask and may collect referenced
versions. B1 protects roots but has no display/recall mask. Disabling the
feature does not undo a return or make such a downgrade safe. Maintenance
must always count active and fork roots, even without labels or with writes off.

Release lane proofs:

- **Floor:** open a DB written by a candidate **with a return event** in the
  floor binary. Read the Session, run one Turn, tick maintenance and verify
  the referenced versions are intact.
- **Flip:** upgrade a floor home to the flip release, return once, then use
  the launcher to roll back to the floor and verify the restored Session.
- **Below-floor probe (not a supported path):** start with a 3.2.12 stable
  guest home, upgrade to the test flip, save, add a distinct Turn and return
  with the default save. Record row IDs, active event/seq, version IDs and
  hashes, the conversation list and detached wire. Launcher-rollback to 3.2.12
  (repeat separately for rc6 if applicable). Record compatible open or refusal,
  visible list, what a new Turn actually sends or why it fails, maintenance and
  slimming effects and every inserted, rewritten or deleted row. Unknown
  non-null context event types may stop a legacy reader before any send; do not
  assume it projects all messages. Re-upgrade and check original records, both
  versions, active base plus any new suffix and another working Turn. Stop and
  report destruction or persistent damage. Never run this on a real home.

## Disposable guest runbook

1. Use the local regression runner on a fresh **worktree** target at the
   exact reviewed SHA, `--seed none`; check ownership and hold it per
   [the regression guide](../regression/README.md). Never use master, a real
   home, a paired account, real provider credentials or the installed service.
   Keep the proof inside the guest. Use Linux, Python 3.12+ without `-O`,
   `git`, and separate non-editable installs with matching source trees.
2. Record the commit/tag and SHA-256 of every wheel. Use the normal candidate
   wheel from this head for `forward`, a second fresh installation of that
   same dormant wheel for `reader` in the floor rehearsal, and verified
   published wheels for `v3.2.12` and `gh-v3.2.13rc6`. Example for each:

   ```sh
   uv venv --python 3.12 /proof/forward
   uv pip install --python /proof/forward/bin/python /proof/wheels/forward/*.whl pytest pytest-asyncio
   /proof/forward/bin/python -I -c 'import importlib.metadata as m; print(m.version("avibe-os"))'
   ```

   Substitute the reported distribution version for `VERSION` below. The
   source directories supply the matching `tests/` and release probe only.
   Run this head's script from its checkout. Each invocation creates a new
   private fixture in `/tmp`, retains it for diagnosis, and accepts no home
   or service address. Save the JSON lines and errors separately per case;
   check the exit status, not just the last line of a pipeline.

   ```sh
   python3 scripts/restore_point_guest.py roundtrip --simulate-flip \
     --forward /proof/forward /src/head VERSION
   python3 scripts/restore_point_guest.py floor --simulate-flip \
     --forward /proof/forward /src/head VERSION --reader /proof/reader /src/head VERSION
   python3 scripts/restore_point_guest.py stable --simulate-flip \
     --forward /proof/forward /src/head VERSION --reader /proof/stable /src/stable 3.2.12
   python3 scripts/restore_point_guest.py rc6 --simulate-flip \
     --forward /proof/forward /src/head VERSION --reader /proof/rc6 /src/rc6 3.2.13rc6
   ```

   `--simulate-flip` is a test-runner patch scoped to the forward scenario
   in a throwaway worker. It verifies the installed default is false first;
   neither the wheel nor any configuration is edited. No instance can opt
   in by argument, environment, HTTP, IPC or setting. The script is not in
   the wheel. For the actual **flip** release omit `--simulate-flip` and use
   its enabled candidate and the published `FLOOR_TAG` reader in `floor`.
   That single run exercises both floor and flip proofs above. Two installs
   of one head are a rehearsal, **not** a published floor.
3. **Round trip.** The fixture uses the main Bot's permanent `ses_main`, real
   Delivery claim and Vibey adapter, a scripted model, test tool and Turn
   owner, Web test client and in-process controller ASGI. No network sends.
   Force real condensing and check the typed input in the stored memo. Save
   A, add the distinct beta Turn (B), preview, return to A with the default
   tick, then to the automatic B. At each cut fetch `/messages` and the Owner
   `/internal/debug/request/preview` at the physical head. Compare complete
   ordered IDs, types and text and the private prepared **bytes**, not merely
   counts or token estimates. A and B must differ, each return must exactly
   reproduce its saved pair, beta must vanish then reappear, and the second
   return must create no duplicate. Verify printed lengths and hashes; do not
   publish the private request files.
4. **Rollbacks.** Seed a permanent Bot home in the reader. Use the atomic
   launcher selection for each generation, an isolated interpreter, service
   registry preparation and an actual launcher CLI read. Run through the
   **first** return only. Repoint to the reader, record version, revision,
   event/sequence, roots, hashes, displayed markers, detached preview and
   every request reaching the scripted provider (or terminal refusal and
   request count). Run retention, version maintenance where available and
   online slimming. Repoint forward, inspect again, run another Turn and
   repeat maintenance. Check the per-table/row/column deltas, including
   startup and CLI effects. Inspect unexpected changes even on exit zero.
5. **Pass** requires exit zero and `passed` for each required case, intact
   old records, root and both decodable versions, and working restored A plus
   accepted suffix on upgrade, never beta. The floor must open, refuse a new
   return, show A, send A plus the new input, and keep that history through
   maintenance. Below-floor display or send may differ: record exactly what
   happened, including a known incompatible open or an unknown-event refusal
   before send. A refusal is not evidence that beta was sent. A missing proof,
   unexplained refusal, lost or rewritten history, damaged root or incorrect
   upgraded request **stops the gate**. Keep the fixture private, report to
   the lead and investigate; do not edit rows or retry on a real instance.
   If damage is confirmed, document it here before proceeding. Once evidence
   is accepted, release and delete only this temporary target via the runner.
