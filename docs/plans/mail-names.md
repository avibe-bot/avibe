# Per-Bot mailboxes

An address belongs to one Bot, independently of its handle. Only a direct owner can change it. The settings API is unreleased: the session flag is absent and writes are refused. Neither the Web process nor a Bot operation starts registration.

- Store each name once. Removing a name closes just that name. Closing the mailbox or removing the Bot role closes all open names together. Reopening restores that group, not individually removed names. After 30 days a new assignment replaces the owner and clears the previous note. A rename claims the new name and closes the old one atomically.
- Serialize name decisions with Bot changes and deliveries in the instance database. Keep one writing address while open. Publish an empty owner-only event after commit. The read model contains no keys or delivery evidence.
- The migration reserves private storage for binding-scoped friendships, receipts and replay decisions. It creates no mailbox. Local history survives rollback. In the new exchange, the hidden flag of earlier builds is no longer read; an older build ignores these tables.
- Before release: switch exchange admission to open names, route letters and replies using the signed address, and connect registration confirmation, receipts and friend management. No page is enabled by the schema or API.

Validation: `tests/test_mail_names.py` covers predecessor writes, name ownership, removal, owner authorization (PERMISSIONS-013), API responses and rollback.
