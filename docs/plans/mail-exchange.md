# Peer mail exchange

The mailbox store, machine-bound identity and relay each own a different decision. The controller must not turn a missing answer from any one of them into permission from another.

* Use the paired backend's pinned HTTPS transport. Match the whole bounded reply, including batch identities, before acting. Never log request, reply or exception data.
* Serialize service work across updates. Fence each helper, dispatch and local commitment with the live pairing, switch and saved slot. A missing directory is a slow, helper-free probe; an empty directory is not a missing directory. Reconcile ambiguous writes by reading back, not by replacing keys.
* Reserve opens before custody. After a verified open check the sender afresh in this pull, then let the store commit the decision. Reply only for committed decisions, never for unavailable custody or directory. Retry outgoing mail with its original UUID, collect notes before confirming them and never infer delivery.
* Leave the switch, CLI, owner decisions, local routing and key replacement alone. A synchronous service entry point is for a later caller, off the controller loop.

Validation: the store tests cannot see lease tokens or a lost write; custody vectors cannot detect a premature disposition. Exercise both through a stateful relay double, including crossed answers, crash/replay, update overlap and disabled startup. Use the isolated file-store harness for verified helper interoperability.
