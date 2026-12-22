# Revise the latest Bot reply: storage contract

A Bot’s permanent Session is its conversation with the owner. An ordinary
Session may instead return a result to a dispatcher. Do not extend eligibility
until the recipient of that result is defined. No IM rooms or inherited history.

The owner-only `GET`/`PUT /api/settings/experimental/revise-latest` accepts
`{"enabled":true}` or `{"enabled":false}`; the default is off. This is a
prospective recording switch, not an edit API. Controller PUT invalidates the
disabled cache inside the writer transaction. Every activation gets a fresh
generation. Consumers must validate it under the writer lock, not use a cached
positive or assume that an existing head is still live.

## Invariants

- Only the owner's reply settles a message. In a Bot shared with another member, that member's answer can therefore end up under a version older than the one they read; no words are lost. Whose reply settles a message is to be decided for the split and the rewrite together before Bots are shared more widely.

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
no second owner reservation and no acknowledged or pending answer winner.
A second reservation marks the head shared even if the input later retires.
Replaying or reclaiming the original Delivery does not. If overtaken, suspension
publishes once instead; reclaim keeps only the witness. A restored display
and its immediate predecessor retain both original versions even after later
speech. Unrevised questions still require ordinary freshness checks.
Receipt, pending, clear, retirement and acceptance bookkeeping use savepoints;
errors do not undo ordinary writes. Failed publication stays pending. The
maintenance worker revisits at most 32 keys per pass, even after disable,
without resending anything or scanning historical messages. A successful
terminal lookup proving that the source, branch or user link is gone closes
the pending entry. A lookup failure leaves it retryable.

## Dependent work

1. Project current display fields, expire operation markers, publish after
   commit, and verify search, unread counts and no repeat push.
2. Expose changes only through authorized, attempt-bound operations with
   receipt replay. Check route, generation, root, author and freeze again.

Before enabling editing, exercise a queued stale button answer across lost
acknowledgement and restart. Require one input, one successor and no second
notification. Verify the first startup on a large cold copy before landing.
