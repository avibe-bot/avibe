# Task and Watch failure ownership

A failed automation belongs to the Agent in its explicitly targeted existing Session, or otherwise the Session that created it. Delivery destinations and Sessions created to execute successful work are not failure owners. A background Session is a valid owner. Technical diagnostics belong on the Run and in the Agent's Harness input, not in workspace notifications.

- Default command Tasks report a one-shot failure immediately, or the second matching failure of a recurring command once. Success resets the streak. Explicit `agent` reports each failure; no Task can fail in silence: a stored or written `none`, until 3.3.1 that very thing, is the default.
- A fallback is one localized sentence naming the Task or Watch. The workspace's existing Open session action points to the creating Session if it still exists; it does not retry a different Session's Turn.
- Failed handoffs do not start another triage chain. Keep the authorization of the original work, distinguish an owner refusing work from a user deliberately stopping it, and use durable acceptance evidence to prevent duplicate handoffs on restart.
- Successful results, Watch events and retries, successful binding-change notices, and ordinary interactive or delegated Agent Run errors retain their existing delivery semantics.

Validation: cover an explicit owner different from the creator, a background creator, no owner, an archived/deleted/refusing owner, post-enqueue Session teardown, and record-only commands. Check both locales, repetition/reset, and absence of user delivery on accepted handoff. Exercise existing Run settlement, replay/deduplication and transport tests alongside these cases.
