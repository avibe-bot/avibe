# Vibey: an accepted input is not necessarily a read input

An accepted steer can still be waiting for the Turn writer to materialize its Message. Waiting for that row in transcript consumption turned a delayed receipt into a failure of unrelated work. Meanwhile recovery moved all the Turn's letters behind fresh arrivals, even if the model had never seen them.

## Contract

* The existing attempt owns acceptance. Check availability **before** committing to another model request. A missing steer stays pending; check again at the next boundary. A Turn without a durable initial input cannot dispatch the model yet. Stop and shutdown must still interrupt waiting.
* When a run closes successfully, release only the trailing unstored reservations under the writer that excludes the receipt. If a receipt won, reconcile its missing predecessors by attempt and consume the prefix in admission order. Do not infer a missed input from a successful Turn's unconsumed rows. After a failure or Stop, the terminal writer (or the same transaction as a late receipt) transfers ownership. Preserve the source priority and submission order for unread work. Only work the model already saw can become a continuation. The existing grouped continuation retains one fact per compatible group, not one Turn per sender. Keep explicit Stop, cancellation, route holds, quota ownership, archive and generation fences.
* A late receipt must wake an eligible running successor, not just an idle Session. Reuse the head claim and ordinary steering checks. No replay of tools or injection directly into another runtime.

## Verification

Drive a real adapter through a delayed materialization across a tool boundary and a final. Race a late receipt with recovery, Stop and restart. Check the next model request, exact owners and queue order, including a mixed batch of read and unread letters. Check that a previously read group still has a single successor. Reporting a terminal local fault is separate.

## A person's work after a local fault

* A failed Turn used to discard the envelope for a person's follow-up even when its Message never reached a model request. T3 can put the words in history but it cannot start a Turn. Use the same terminal writer and carry projection as Stop for unread personal steers, including late receipts; don't replay read words or override archive, quota or outage ownership.
* Continue a person's accepted Turn from the committed transcript before emitting a failure, not by dispatching the original prompt again. Spend one allowance on the logical Turn under the writer, so a restart cannot renew it. Keep Stop, cancellation and committed finals authoritative. Source errors and explicit model limits retain their existing policies.
* Exercise an injected local fault before input consumption and after a tool, repeated faults, restart, competing recovery, Stop and late receipts. Assert actual requests, results and notices, not just a retry counter.
