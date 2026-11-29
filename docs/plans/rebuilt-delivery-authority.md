# The actor of a rebuilt Agent turn

A Delivery has two different identities: its transcript author (often a Task, Watch or Show event) and the actor whose permissions the child receives. Keep the former for routing and display. Restore the latter from the record that admitted the input, before overlaying dispatch metadata. The actor of the Session, the current definition, the wake-up request and the controller's environment are not substitutes.

| Stored input | Execution authority |
| --- | --- |
| Scheduled Task, Watch follow-up, hook, webhook | The resource snapshot the definition carried when this input was admitted, even when the delivery destination is an IM channel. Shell commands/waiters use their independent definition environment. |
| Delegation, fork, Bot run | The initiating Run's stamped authority. A fork selects native history; it does not confer the parent's or destination Bot's authority. |
| Run/Vault callbacks, failure and idle notices | The parent Run, admitted input, or requester that authorized the continuation. A Health notification with no recorded caller does not acquire one by inference. |
| Show dispatch | The Show actor stamped on the reservation, not the event ID. |
| Workbench, Bot conversation, user-click retry | The admitted user and matching snapshot. The invisible Vibey retry is a user click even though its transcript author is Harness. Ordinary IM messages do not establish a Workbench identity. |
| FIFO, send-now starting a turn, retained retry, carry, restart | The original Delivery or its materialized Message. A newly started child never inherits authority from its predecessor. A native steer of an existing Turn does not create another child or change its tool authority; this change does not isolate live cross-authority steering. |
| Vibey job hand-over; OpenCode poll restoration | Recover from the original input of the owning Turn. A missing linked Turn is not evidence that a poll or job was local. Unlinked released records retain the existing legacy fallback. |

**Compatibility.** New admissions add a local/represented origin receipt to the first event in the existing v1 Delivery history; no table, column, backfill, or rewrite of old Message rows. Older readers can append to this history without removing fields on existing events. A local receipt and remote claims contradict one another. Missing claims on a represented admission, malformed evidence, mismatched direct subjects, and disagreement between a scheduler's two captured copies do not confer local authority. A released row without an origin receipt and without any trusted remote evidence retains its prior behavior. This is not proof it was local: if all evidence was lost *before admission*, the two cases are indistinguishable. This change does not manufacture an identity for such a record.

**Policy.** The saved role and ACL claims travel intact; existing instance binding, Project, Agent and service checks still decide access. There is no new browser-session expiry or live membership refresh. A later edit or transfer does not promote or demote an already admitted input. Consequently a same-binding role change need not revoke an existing snapshot immediately.

**Upgrade boundary.** New managed OpenCode generations start tools at an anonymous-remote floor unless a live per-session binding overrides it. An OpenCode server already running before upgrade keeps the shell hook it loaded. On a shared instance, a member's or editor's saved-delivery Turn already running on that server can still run a tool before Avibe restores its poll. That interval is not fenced by this change and ends when that server generation ends. Existing work is not interrupted automatically.
