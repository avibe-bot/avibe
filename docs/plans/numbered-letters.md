# Numbered letters in message operations

The two stores have distinct delivery rules. Share only the local number allocator, caller transaction and read budget. Keep transport identity and subjects out of ordinary messages. When release is off, check one metadata key and do not consult mail history, even for an address filter.

- Count only explicit answers as hops. Existing tests treated unrelated reads as parents. Exercise a chain at the ceiling, a fresh send to the same and a different address, and an answer to an older parent, both locally and across instances. Rate limits stay independent.
- Store numbers atomically with incoming and outgoing letters, never a request or a duplicate. Check rollback, deletion, non-reuse, older rows without numbers and private query access. The existing message allocator cannot test rollback of letter admission.
- Run both projections on one snapshot. Read ordinary messages first, then letters within the remaining 100 entries and 16 KiB, then order the returned items by time. Test a mixed boundary and count statements, including all four operations with release off. Check that guessing another partner's number neither discloses nor changes a letter.
- Fence withdrawal against a concurrent first attempt, preserve uncertain custody and keep owner closure separate from sender withdrawal. Check state transitions, answer and expiry boundaries and explicit access to quiet letters.
- Reuse the authenticated worker and send lane. Verify wrong-parent, stopped, stale and impersonated requests, including retraction by a different proposer. Check card and group projections separately: the public writing address never carries an owner's note.
