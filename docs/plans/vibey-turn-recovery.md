# Vibey: an accepted input is not necessarily a read input

An accepted steer can still be waiting for the Turn writer to materialize its Message. Waiting for that row in transcript consumption turned a delayed receipt into a failure of unrelated work. Meanwhile recovery moved all the Turn's letters behind fresh arrivals, even if the model had never seen them.

## Contract

* The existing attempt owns acceptance. Check availability **before** committing to another model request. A missing steer stays pending; check again at the next boundary. A Turn without a durable initial input cannot dispatch the model yet. Stop and shutdown must still interrupt waiting.
* When a run closes successfully, release only the trailing unstored reservations under the writer that excludes the receipt. If a receipt won, reconcile its missing predecessors by attempt and consume the prefix in admission order. Do not infer a missed input from a successful Turn's unconsumed rows. After a failure or Stop, the terminal writer (or the same transaction as a late receipt) transfers ownership. Preserve the source priority and submission order for unread work. Only work the model already saw can become a continuation. The existing grouped continuation retains one fact per compatible group, not one Turn per sender. Keep explicit Stop, cancellation, route holds, quota ownership, archive and generation fences.
* A late receipt must wake an eligible running successor, not just an idle Session. Reuse the head claim and ordinary steering checks. No replay of tools or injection directly into another runtime.

## Verification

Drive a real adapter through a delayed materialization across a tool boundary and a final. Race a late receipt with recovery, Stop and restart. Check the next model request, exact owners and queue order, including a mixed batch of read and unread letters. Check that a previously read group still has a single successor. Later changes cover recovery of a person's work and reporting a terminal local fault.
