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

## Dependent work

1. Freeze on fresh owner Delivery reservation, not materialization. A stale
   witness never rejects an answer. A split restores the held display as a
   higher revision and reserves at most one successor per Delivery.
2. Project current display fields, expire operation markers, publish after
   commit, and verify search, unread counts and no repeat push.
3. Expose changes only through authorized, attempt-bound operations with
   receipt replay. Check route, generation, root, author and freeze again.

Before enabling editing, exercise a queued stale button answer across lost
acknowledgement and restart. Require one input, one successor and no second
notification. Verify the first startup on a large cold copy before landing.
