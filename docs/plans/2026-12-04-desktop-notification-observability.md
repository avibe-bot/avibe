# Desktop notification observability

## Outcome

A signed macOS Desktop package can explain its notification behavior without
screen inspection or Full Disk Access:

- every valid Desktop notification candidate reaches one terminal decision
  record (`delivered`, `suppressed`, or `coalesced`);
- `vibe desktop notifications --limit N` returns the newest decision records
  and the notifications Avibe currently has in Notification Center as JSON;
- the decision log contains no notification body, message preview, command,
  output, or user-authored display label.

This is observability only. It does not change eligibility, copy, preferences,
delivery, withdrawal, permission prompts, or notification activation.

## Ownership

The Runtime notification loop owns policy decisions. It attaches a bounded,
content-free source identity and title category to each candidate and records
the first terminal decision through the native sink.

The Desktop shell owns the local JSONL decision log and the native
`UNUserNotificationCenter` query. A standalone CLI process cannot query Avibe's
delivered notifications directly because it does not run under the Desktop
bundle identity. The CLI therefore writes one bounded, expiring request beside
the Desktop state files; the signed Desktop process answers it atomically with
its own delivered-notification snapshot.

The CLI reads only:

- `notification-decisions.jsonl` and its single rotated predecessor;
- the response matching its request ID.

It never reads the macOS notification database and requires no new system
permission.

## Decision record

Each JSONL line has schema version 1 and these fields:

- `timestamp`: UTC RFC 3339 with milliseconds;
- `source`: `{kind, id}`, where kind is `session`, `task`, `run`, `approval`,
  or `shell`;
- `decision`: `delivered`, `suppressed`, or `coalesced`;
- `reason`: a stable machine-readable reason;
- `title_category`: `approval_requested`, `answer_requested`,
  `run_succeeded`, `run_failed`, `run_canceled`, or `shell_notice`.

Identifiers are bounded and stripped of line/control formatting. Notification
title text, subtitle text, body text, quick replies, message previews, task
names, session labels, command text, and output are never written to this log.

The active log is capped and rotates to one predecessor before a new record
would cross the cap. Logging failures never change notification behavior.

## Delivered snapshot

On macOS the signed Desktop process calls
`UNUserNotificationCenter.getDeliveredNotifications`. Each returned item
contains the native identifier, delivery timestamp, title, subtitle, category
identifier, and thread identifier. The body and `userInfo` are omitted.

The request and response are bounded, versioned, UUID-bound, short-lived, and
atomically written. A stale response or one for another request is ignored.
Non-macOS shells answer `unsupported`; a missing/running-old Desktop is reported
as unavailable by the CLI rather than falling back to private OS storage.

## Validation

- Runtime-host tests cover delivered, suppressed, and coalesced decisions,
  including recurring command success and answer/completion coalescing.
- Decision-log tests cover schema/privacy fields and rotation bounds.
- CLI tests cover newest-first bounded reads, malformed-line degradation,
  request/response identity, timeout, parser routing, and JSON output.
- Native unit tests cover request validation and response persistence where
  practical. The final `UNUserNotificationCenter` call is verified manually on
  a signed package.
- The signed-package acceptance for #4814 checks:
  1. a recurring command Task success appears as `suppressed` with reason
     `recurring_command_success` and no delivered notification;
  2. a result with quick replies appears in the delivered list with
     `New reply` / `新回复` as its native title or subtitle;
  3. the command works without Full Disk Access and without opening Notification
     Center.

### Signed-package acceptance procedure

Run these steps from an Agent turn in the signed macOS Desktop package so the
bundled Runtime's `vibe` shim is first on `PATH`.

1. Capture a baseline:

   ```sh
   vibe desktop notifications --limit 100 > /tmp/notifications-before.json
   ```

2. Run a recurring command Task to a successful terminal result, then capture
   the result:

   ```sh
   vibe desktop notifications --limit 100 > /tmp/notifications-after-task.json
   ```

   The newest matching decision must have the Task definition ID as
   `source.id`, `source.kind == "task"`, `decision == "suppressed"`,
   `reason == "recurring_command_success"`, and
   `title_category == "run_succeeded"`. The delivered identifiers must not gain
   a notification for that Task success.

3. Produce an Agent result with quick replies while the Avibe window is not
   focused, then capture again:

   ```sh
   vibe desktop notifications --limit 100 > /tmp/notifications-after-reply.json
   ```

   A new delivered item must have `New reply` or `新回复` in `title` or
   `subtitle`, and a non-empty answer `category_identifier`. The matching
   decision must be `delivered` with reason `system_accepted` and title category
   `answer_requested`.

4. Confirm all three files contain no `body` or `userInfo` field. The command
   must work without opening Notification Center and without granting Full Disk
   Access.

## Progress

- [x] Existing notification policy and macOS native owner inspected
- [x] CLI/native identity boundary established
- [x] Decision records and rotation implemented
- [x] Native inspection bridge and CLI implemented
- [x] Focused tests pass
- [ ] Serial release-equivalent builds pass
- [ ] Exact-head CI, Codex review, zero unresolved threads, and CLEAN PR
