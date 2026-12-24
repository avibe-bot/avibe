# Mail friendship exchange

A mailbox address is not permission to write. Only the local owner's choice of an instance and pair grants access. The relay has a second, less permissive routing filter: it only needs the two identifiers in a mark, not the local name, note or request.

- Persist the local decision and any pending delivery together, before contacting the relay. Only a request can travel without the destination already having the sender's mark. Apply the local list to the relay before sending the request or its answer. On an uncertain change or a mismatched revision, compare the complete active set and fix both differences in one change. Commit the reply only against the revision read before the call. A restored database therefore replaces relay marks with its own set.
- Keep pending operations scoped to the pairing. Never carry one through a reset. Removal revokes admission and ends outgoing work immediately. A closed mailbox does not accept requests. Keep the existing release guard and worker; never hold the database writer over network or custody work.
- A request is checked against the current directory entry by number and a local open name. A request cannot reveal its disposition to the sender. Confirmation requires the matching pair and request; an empty confirmation advances the friendship without creating an inbox entry. Preserve decisions on retry, including after a receiving key changes.
- Cover the additive upgrade and reset with pending work, exact wire shapes and revision conflicts, lost replies and concurrent removal, two isolated local instances, crossed requests, the incoming cap, and mismatched identity or name. Existing letter tests use pre-authorized pairs and cannot exercise any of these transitions.

- A saved address retains its number after removal. Only an explicit owner add or approval of a move can reassign it. Check both a later rename and an already accepted second number after removal: the active-friend test alone misses both.
- Check local filters before spending a directory lookup and again under the writer. A newly claimed label cannot replace an earlier friend's address or a former local address. Existing rename coverage only exercises two established friends, not admitting a new friend at a reused label.
- Check the independent request quota, hourly refusal retries, note collection, stale revision without a write, expiry before the next sweep and invalid list replies. Successful exchange alone cannot show whether an ordinary letter was starved or a repeated confirmation was refused. Assert the receipt, absence of an inbox entry, and refusal of blank submissions. Check a stopped pair at dispatch and replies crossing routes: ordinary removals and same-route replies do not exercise those outcomes.
- Verify that the migration's head table and column requirements match fresh installs, not just that the migration can be replayed.

## Owner decisions and local notifications

- Use the existing direct-owner boundary for reads and edits. Check the pairing, release and local entry again under the writer after a directory lookup, without holding either lock during the request. Answer and remove by local entry ID, not an address or a number supplied by another instance. A Bot may only propose from its own Session and writing name. Proposals are local until approval; no new CLI or wire verb.
- Publish empty updates only after commit. Queue each private Mail line in the transaction that changed the list or mailbox. Hand it off once under the existing idle reservation, including after closing the last mailbox. No new worker. Check restart, rollback, races and the separation between private lines, outside claims and ordinary unread notices.
- Check direct and delegated reads and writes, refusal with release off, proposal and request expiry, and the indexed count and per-name usage plans. The mailbox settings read groups retained incoming letters by recipient Bot and name; it does not maintain a second history or run on a turn.

No release switch, change to custody, or bump of the minimum client until both the friendship and receipt protocols are present.
