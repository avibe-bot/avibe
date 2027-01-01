# Per-Bot mailboxes

An address belongs to one Bot, independently of its handle. Only a person who manages the instance (its owner or a Member) can change it, never an Agent. Offer settings only to them, while released for this instance. Neither the Web process nor a Bot operation can grant release. With the preview withdrawn, suspend exchange at the next live check, including any pending withdrawal. Do not change the names, queue or key. Outgoing deadlines keep running.

- Store each name once. Removing a name closes just that name. Closing the mailbox or removing the Bot role closes all open names together. Reopening restores that group, not individually removed names. After 30 days a new assignment replaces the owner and clears the previous note. A rename claims the new name and closes the old one atomically.
- Serialize name decisions with Bot changes and deliveries in the instance database. Keep one writing address while open. Publish an empty owner-only event after commit. The read model contains no keys or delivery evidence.
- The migration reserves private storage for binding-scoped friendships, receipts and replay decisions. It creates no mailbox. Local history survives rollback. In the new exchange, the hidden flag of earlier builds is no longer read; an older build ignores these tables.
- Derive runtime eligibility from release and open names; neither a default Bot nor an instance domain identifies a recipient. Only an open writer can submit mail. A closed mailbox still has local history. The built-in Skill is resolved and rechecked against the calling Bot's mailbox.
- Require signed content version 2. The wire carries names, not local Bot handles. A reply uses the original addressed name and immutable author instance. Recheck ownership and the pinned friendship at dispatch. Older unsent work ends locally, preserving uncertainty for prior attempts.
- Read the pinned pair and the addressed Bot under the delivery writer. Only a matching answer can advance a pending friendship. Store the letter, receipt and replay result atomically using full synchronization, keyed by sender and letter across receiving keys. Use the known instance label, not a claim in the content. Do not expire decisions without a signed clock.
- Before release: connect friend management, request handling, receipt transport and retry-envelope persistence. No page is enabled by this change.

Validation: `tests/test_mail_names.py` covers predecessor writes, name ownership, removal, owner authorization (PERMISSIONS-013), API responses and rollback.
