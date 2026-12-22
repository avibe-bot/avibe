# Peer mail exchange

The mailbox store, machine-bound identity and relay each own a different decision. The controller must not turn a missing answer from any one of them into permission from another.

* Use the paired backend's pinned HTTPS transport. Match the whole bounded reply, including batch identities, before acting. Limit pulls to 100 seconds, other calls to 20 seconds, including headers. Unexpected errors name only the operation and exception type.
* Serialize service work across updates. Fence each helper, dispatch and local commitment with the live pairing, switch and saved slot. A missing directory is a slow, helper-free probe; an empty directory is not a missing directory. Reconcile ambiguous writes by reading back, not by replacing keys.
* Reserve opens before custody. After a verified open check the sender afresh in this pull, then let the store commit the decision. Reply only for committed decisions, never for unavailable custody or directory. Defer individual items independently; withdrawal takes precedence over all other work.
* Validate submissions before network or custody work. After 30 seconds of contention, a current pin and matching label map are required to queue. Share a 95-second budget across admission, discovery and one send. Leave note draining and retries to the lane; stop that outbox pass on a network failure.
* Retry by immutable peer and letter IDs for a day from entering the waiting state. Mark possible acceptance just before writing, after connection and final fences. Retract only this try on a definite refusal. Never infer delivery.
* Check our own address on activation, pairing and address changes, and hourly. Otherwise an idle round checks custody and pulls once; collect notes for up to 21 days after known or possible acceptance, on demand or to finish an interrupted confirmation.
* Leave the switch, CLI, owner decisions, local routing and key replacement alone. A synchronous service entry point is for a later caller, off the controller loop.

Validation: the store tests cannot see lease tokens or a lost write; custody vectors cannot detect a premature disposition. Exercise both through a stateful relay double, including crossed answers, crash/replay, update overlap and disabled startup. Use the isolated file-store harness for verified helper interoperability.
