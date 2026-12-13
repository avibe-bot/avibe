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
