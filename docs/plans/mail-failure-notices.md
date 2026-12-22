# Late mail failures

A successful submission is not a delivery receipt. A later refusal, a local stop to retries, a block or an unpair must reach the sending Bot without disclosing the letter to anyone else.

* Update the receipt and the sender's unseen set in the same SQLite transaction, including bulk endings. Track only transitions into failure; a more precise reason is still the same event. Remove an overturned failure or purged letter. Do not backfill old history.
* Reuse indexed runtime records, not a migration or a growing JSON list. Use opaque membership keys, never a correspondent, reason or letter text. The marker is separate from unread mail. A direct send result consumes only its own failure. A sender-scoped sent listing acknowledges only the failures actually returned, under the same writer reservation. Owner history and unrelated reads never acknowledge them.
* Reconcile on the existing worker. Compute the count under the idle reservation, never at scan time. The delivery and marker commit together. Only a proven unwritten retirement can retry; after delivery no new failure can re-notify until a listing shows an unseen failure. Preserve the existing unread cycle and the switch and Bot eligibility guards.

Validate through real store, reset, exchange and delivery-manager boundaries. Check rollback, restart, stale scans, partial listings, reason changes, mixed unread and failure notices, private payloads and indexed lookups. The separate shutdown correction rolls back only the refused dispatch's reservation even if admission just closed.
