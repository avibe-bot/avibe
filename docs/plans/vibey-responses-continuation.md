# Vibey Responses continuation: ownership and HTTP fallback

Ordinary full-history HTTP is the default. Native admission requires **both** a qualified engine manifest and evidence of an upstream WebSocket create on that exact Source projection. Both release-owned sets ship empty. An engine version, a successful HTTP request, or another Source using the same vendor is not evidence. This change introduces no activation setting and does not qualify subscriptions.

A parent belongs to the Session that committed it. A local Web turn, a Harness turn and an IM turn do not need the same author to continue. Each must still be an instance-dispatched, active Turn for that Session and initial Delivery. A recorded external authority must retain Session and Agent access. Changing the conversation cut, route/model, Source, credentials, engine generation, or connection cannot transfer a parent. The upstream principal and the author of a message are different identities.

| Observation | What the gateway and adapter do |
| --- | --- |
| The live gateway proves the create was not written upstream, including expiration of an idle parent before write | Convert the live native grant to a one-use handback. After a clean, event-free terminal, POST the **complete** original input through ordinary resolution in the same Turn. Check the Turn, input witness and requested model again on consumption; do not pass the native grant, handback, or parent upstream. |
| Another call owns the Session, or the launch is stale | Do not issue a handback. One request's refusal cannot say what the other request wrote. |
| Correlated pre-output rejection of a delta's parent | Existing one-shot, same-route native full rebuild; no second recovery. |
| Qualified engine reports a correlated `native.upstream_error` | Preserve partial output; surface only the closed code/message and actual status (0 means absent). No commit, parent, resend or Source switch for this call. Ordinary Source classification/settlement may change routing of subsequent calls. |
| Lost response, conflicting receipt, unsupported control, or older engine reporting `unknown` | Unknown delivery. No replay, continuation or inference about the provider. |

The 60-second idle limit applies **between** turns. During a turn, a stalled create upload and each silent engine read have separate waits with the HTTP provider silence budget. When an upload expires, bytes may already have reached the engine: abort that socket and report unknown delivery. There is no total turn deadline. As with HTTP, the adapter leaves the pre-header wait to the gateway, then bounds each next read. Stop still owns and retires the call and its leases.

The regressions use a loopback engine, SQLite Turn/Delivery claims, the real adapter/gateway, and simulated time. They cover Session ownership, revoked or superseded authority, handback contention and expiry, partial errors, silence and Stop. The existing default-path tests pin HTTP bytes, routing locks and authority reads. These are product-contract tests, not evidence about a particular provider or deployed engine.
