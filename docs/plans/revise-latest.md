# Revise the latest Bot reply: storage contract

A Bot’s permanent Session is its conversation with the owner. An ordinary
Session may instead return a result to a dispatcher. Do not extend eligibility
until the recipient of that result is defined. No IM rooms or inherited history.

Topics are always on, and the persisted `experimental.topic-list` `state_meta`
record carries the prospective revision generation (`generation` / `since`).
Existing enabled topic settings without a generation use `initial`. Startup
migration (`topic_list_setting.ensure_migrated`) rotates it once when upgrading
an instance whose switch was previously off. The controller reads it under
the writer lock without caching either value. The old separate setting stays
untouched and unused.

## Invariants

- A message under which a person has written can no longer be changed, whoever wrote it. Only the owner's reply freezes the version his device had and can split it. In a Bot shared with another member, that member's answer can therefore still end up under an older version than the one they read, when the owner's first stale reply restores it; no words are lost.

- A newly queryable Vibey result reserves a non-editable pending head before
  its Web receipt. Its matching delivery keeps a concurrent freeze. Real
  outward speech supersedes earlier speech, even if the new display cannot
  be revised. Reads, tools and Harness inputs are not speech or answers.
- A target must still belong to this visible Bot and the current local root.
  No lookup of the most recent *eligible* historical row. No implicit revival
  of a superseded, answered or withdrawn message.
- Revision 1 records display text and optional button labels. The original
  model payload, message identity, transcript order, Run copy and read stamp
  are separate. Private snapshots are immutable. Fold a later acknowledged
  answer into the display, never into an old snapshot.
- Additive migration 0137 creates empty independent tables. No history scan,
  startup index on messages, or backfill. The wide snapshot table is subject
  to the startup guard. Test downgrades drop the experimental tables only;
  ordinary same-epoch rollback uses the previous binary, not a downgrade.

## The reservation and acceptance gap

A fresh owner Web send takes the SQLite writer before checking permission,
replay, setting generation and the local head. The first Delivery id freezes
that head, even before its outward receipt. If that freeze, restoration or
split reservation fails, roll back admission and return a retryable error.
A missing or invalid held version is not an error. Never guess which version
was held from a button hash or a current Session read.

A verified older display of the same message is restored as a new revision.
Its origin and the intervening latest revision stay in the private tables.
The accepted user row stores ordered Delivery keys, not quotes or revision
history. Start and steer use these keys to resolve the same facts after a
restart, including a non-leading reply in a merged batch. The linked newer
display is an already-read output ordered after the real user row, not an
input, model message, Run or notification. Never rebuild a deleted source.

A queue or ambiguous receipt keeps the split. A final retirement releases the
newer display without inventing a user. A retryable composer rejection instead
restores the newer display on the original row; reclaiming the same key
re-pins the held version. Both rewrites require this Delivery's frozen head,
no later transcript row from any author or route, no second owner reservation
and no acknowledged or pending answer winner.
A second reservation marks the head shared even if the input later retires.
Replaying or reclaiming the original Delivery does not. If overtaken, suspension
publishes once instead; reclaim keeps only the witness. A restored display
and its immediate predecessor retain both original versions even after later
speech. Bound answers to unrevised questions still require freshness checks.
A plain tap on a discarded or non-transcript message sends only the words;
a bound answer still gets a 404. Receipt, pending, clear, retirement and
acceptance bookkeeping use savepoints. A statement failure is isolated, but
a whole-transaction rollback must reach the caller. Failed publication stays
pending. The maintenance worker revisits at most 32 keys per pass, even after disable,
without resending anything or scanning historical messages. A successful
terminal lookup proving that the source, branch or user link is gone closes
the pending entry. A lookup failure leaves it retryable.

## Read contract

`/api/session` advertises `revise_latest` to members when enabled. Only then
are display `revision`, `revised_at`, `withdrawn` and `seen_revision` lifted
onto eligible messages. Edits are atomic; no operation in progress is exposed.
Server snapshots and attempt details are not display data. A revision never
orders the conversation. Clients discard strictly older revisions and accept
equal-revision updates such as a button choice.
Only a split's successor `output` carries top-level `revision_successor: true`, for every reader even with editing disabled.

The first served revision and `mark_read: false` ship together. Only literal
false on the existing mark-read POST observes without clearing unread messages.
It ignores the cursor, returns `updated: 0` and current unread maps, including
when disabled. A real owner can supply at most 20 `{message_id, revision}` pairs
as `seen_revisions`. Advance only this Bot's rewritten messages, never past the
current version. Ignore future claims. Observations alone send no events.

A withdrawn slot has no words or actions. The Inbox keeps the activity clock
and tries the next 20 preview candidates; after 21 consecutive withdrawals it
shows a blank preview with no preview time. Search, Find and `transcript`/`turns`
read current display words. Raw Message, Delivery and Run JSON can retain the
original model record. A delivered alert cannot be recalled.

Publish from committed rows. Web sends use the local broker; controller writes
use the existing event stream. An accepted split emits its new, already-read
output immediately after the owner input. No second result, push or badge.
Reload after a dropped event; publishing is not a condition of committing.

## Command transaction

`room.rewrite` and `room.withdraw` address `message_id@revision`. The reference
is not a credential. The existing verified CLI invocation supplies the caller
Session; local processes running as the same owner are trusted. There is no
per-process or per-attempt fence. A remaining process in that Session can use
a matching reference during another eligible Turn.

Decode the complete input before taking the SQLite writer. Under it require
owner, chat and Agent access, visible Bot and same author in that Session.
An exact Session, message, base, verb and body replay returns only its original
receipt, even after disabling, a freeze or Turn end. Otherwise check the
enabled switch, active Turn, IM provenance, freeze, generation, branch, head
and revision. The controller's current reply-enhancements setting determines
whether trailing buttons are parsed.
One conditional replacement writes snapshot, receipt, display and head. An
unread withdrawal consumes unread once. Defer publication until commit; a
lost response is recoverable by repeating the same operation.

The execution copy of a scheduled Harness batch can receive one current
reference at start or steer, never beside an unscheduled Show action or
in a Turn that has accepted a person's input. It grants nothing. Receipt,
offer and command check the same
stored route, including accepted and in-flight steers. A quota continuation
inherits all its cuts, not just its Harness label. A Retry or carried input
keeps the route of its source. Follow at most eight predecessor Turns in the
same Session; unreadable, missing or excessive ancestry prevents editing.
A refused steer still carries its original snapshot when it is queued.
Work that an IM Turn started itself, a delegated run, a Task or a Watch, comes back as an ordinary Harness input without a stored link to its origin; the Bot can change its message in that later Turn.

## Taking back a file or a picture

A message with a file or a picture cannot be changed, but it can be taken back
(Product, 2026-12-28). It has no version until then: it gets its first one in
the write that takes it back. A card or a request for a secret in it, or a Turn
whose words went to a chat app too, still holds it.

Its links are closed in the same write (`media_objects.expires_at`), for every
reader and for the file, its details and both previews. The file on the disk
stays, and so does the Agent's memory, which asks `revoked_at` alone. One file
has one link in a chat, so the link stays open while another message shows it
too, and where more than 1,000 rows stand since it was made: then it was made
for an earlier one. A new message that shows the file opens the same link
again. A message before which he went back shows nothing. A link of
another chat is never touched, nor that of a file a person gave.

Not undone: who has it open keeps what he sees, and a picture of the work steps
that had the same link is no longer shown there. A version before this one does
not ask `expires_at`: there the link opens again, the message stays taken back.

A person has no way to take back a message that was delivered. One that still
waits can be removed, with a file or without.

## Before enabling

Before enabling editing, exercise a queued stale button answer across lost
acknowledgement and restart. Require one input, one successor and no second
notification. Verify the first startup on a large cold copy before landing.
