# Late mail failures

A successful submission is not a delivery receipt. A later refusal, a local stop to retries, a block or an unpair must reach the sending Bot without disclosing the letter to anyone else.

* Update the receipt and the sender's unseen set in the same SQLite transaction, including bulk endings. Track only transitions into failure; a more precise reason is still the same event. Remove an overturned failure or purged letter. Do not backfill old history.
* Reuse indexed runtime records, not a migration or a growing JSON list. Use opaque membership keys, never a correspondent, reason or letter text. The marker is separate from unread mail. A direct send result consumes only its own failure. Show unseen failures oldest first, then the newest other sent letters. Read before taking a writer; acknowledge only failures shown to the sender. A busy writer leaves them unseen. Owner history and unrelated reads never acknowledge them.
* Wake the existing worker after commit; reconcile even after a missed hint. Compute the count under the idle reservation, never at scan time. The delivery and marker commit together. Only a proven unwritten retirement can retry; after delivery a partial look permits another notice for the remainder. Preserve the unread cycle and the switch and Bot eligibility guards.

Validate through real store, reset, exchange and delivery-manager boundaries. Check rollback, restart, stale scans, partial listings, reason changes, mixed unread and failure notices, private payloads and indexed lookups. The separate shutdown correction rolls back only the refused dispatch's reservation even if admission just closed.
