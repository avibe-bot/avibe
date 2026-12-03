# Show live delivery and authorization

A Show event subscription belongs to one page. Route `show.event` and `show.dispatch` by their structured Session ID before serialization or enqueue; keep authorization and shutdown signals as wake-ups only. The Workbench `/api/events` subscription has a different, multi-Session projection and is intentionally unchanged.

A private remote Show connection verifies its own signed cookie, host and canonical current authorization. Stable admission resolves once. If first use materializes a binding or claims, or a successful refresh publishes a fresh revision watermark, discard the provisional decision and confirm against the new evidence. Admission and live revalidation each permit at most one such confirmation; continued instability fails closed. Public and local admissions do not resolve a remote identity. An accepted grant is not shared between connections, even for the same browser. No schema change or cache TTL is involved.

| Decision input | Per-connection evidence |
| --- | --- |
| Enabled/paired config, signing secret, instance, kind, backend, managed host | Atomic config file identity around canonical load and decision; new identity requires current admission. Config recovery affecting remote access is unavailable. |
| Custom request host | Validated active-hostnames file, bound to this instance; reread on file replacement. |
| Device authorization revision | Strictly validate the durable file and same-instance high-water; another instance's well-formed file is absent for this pairing. Check the resolver's effective monotonic value and its producer-time freshness, including an acknowledgment held in memory after a failed write. A same-value freshness renewal does not resolve. |
| Binding reset or retirement | Reset marker existence; retirement, binding state/kind/generation in SQLite. |
| Browser and account sign-out | Accepted browser SID, binding, subject and sign-in time; canonical SID ledger and registry/cutoff queries. |
| Authorization claims | Reference row, or released inline claims' instance/subject/scope record. Compare claims and state, not a rounded modification time. |
| Time-only changes | Cookie expiry, shorter organization idle limit, legacy reference expiry, claims refresh, revision freshness and canonical outage-grace end. Refresh timing alone is not changed authority. |
| Show page/link | Keyed page row for the admitted Session: online for private; public and the exact admitted share ID for public. No independent Project/Resource ACL on `/show`. |

Each protected replay, event or dispatch is selected and formatted before its final check. Both HMR pumps check after receiving a message and before forwarding it, as does the upgrade after the runtime handshake. The final stable check is the handoff's linearization point: no frame whose final check observes revocation is handed off. At most one already-checked frame per direction and previously buffered transport bytes can still arrive. Nothing holds a storage or admission lock over network I/O.

After upgrade, a terminal event can carry `remote.authorization` and the socket can send a close code. If the accept check fails **before** upgrade, ASGI refuses the HTTP handshake (403): there is no WebSocket frame or close code on the wire, and no renewed cookie is sent.

A check reads indexed rows in one SQLite transaction, bracketed with file observations. Ambiguity or unreadable state ends delivery as unavailable. If a timing-only refresh commits during admission, keep the earlier baseline; the next handoff must check the new claims. A changed capability/identity projection requires reconnect.

The grant end is fixed at resolution, capped by identity expiry and any canonical outage grace. Idle checks cannot slide it. A pending refresh is retried at the resolver's backoff deadline, not per event; a new resolve must authorize any extension. Plain unknown-revision grace without a due refresh does not trigger retries. Authorization wake-ups and the existing heartbeat (15 s for events, 1 s for HMR) detect changes independently of delivery. Disconnect cancels HMR pumps and monitors and drops the subscription.

Validation: normal current/denied transitions through signed sessions, independent SQLite writers and file changes, replay and queued delivery, event WebSocket close reasons, isolation between cookies, equal-revision refresh, and loopback HMR transport in both directions. End-to-end load measurements belong to the isolated regression environment, separately from Workbench traffic.
