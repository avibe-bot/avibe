# Show live delivery and authorization

A Show event subscription belongs to one page. Route `show.event` and `show.dispatch` by their structured Session ID before serialization or enqueue; keep authorization and shutdown signals as wake-ups only. The Workbench `/api/events` subscription has a different, multi-Session projection and is intentionally unchanged.

A private remote Show connection verifies its own signed cookie, host and canonical current authorization. Stable admission resolves once. If first-use migration creates an authority row or binding during admission, it may resolve once more against that new state. Public and local admissions do not resolve a remote identity. An accepted grant is not shared between connections, even for the same browser. No schema change or cache TTL is involved.

| Decision input | Per-connection evidence |
| --- | --- |
| Enabled/paired config, signing secret, instance, kind, backend, managed host | Atomic config file identity around canonical load and decision; new identity requires current admission. Config recovery affecting remote access is unavailable. |
| Custom request host | Validated active-hostnames file, bound to this instance; reread on file replacement. |
| Device authorization revision | Durable monotonic value, freshness against the producer timestamp and the current resolver watermark. Renewing the same fresh value does not resolve. |
| Binding reset or retirement | Reset marker existence; retirement, binding state/kind/generation in SQLite. |
| Browser and account sign-out | Accepted browser SID, binding, subject and sign-in time; canonical SID ledger and registry/cutoff queries. |
| Authorization claims | Reference row, or released inline claims' instance/subject/scope record. Compare claims and state, not a rounded modification time. |
| Time-only changes | Cookie expiry, shorter organization idle limit, legacy reference expiry, claims refresh, revision freshness and canonical outage-grace end. Refresh timing alone is not changed authority. |
| Show page/link | Keyed page row for the admitted Session: online for private; public and the exact admitted share ID for public. No independent Project/Resource ACL on `/show`. |

Each protected replay, event or dispatch is selected and formatted before its final check. Both HMR pumps check after receiving a message and before forwarding it, as does the upgrade after the runtime handshake. The final stable check is the handoff's linearization point: no frame whose final check observes revocation is handed off. At most one already-checked frame per direction and previously buffered transport bytes can still arrive. Nothing holds a storage or admission lock over network I/O.

A check reads indexed rows in one SQLite read transaction and brackets that snapshot with file observations. Full resolution runs only for changed inputs or a reached deadline. Ambiguity or unreadable state ends delivery as unavailable. A changed capability/identity projection requires reconnect. While idle, authorization wake-ups and the existing heartbeat (15 s for events, 1 s for HMR) detect changes without making the timer a grant. Disconnect cancels HMR pumps and monitors and drops the subscription.

Validation: normal current/denied transitions through signed sessions, independent SQLite writers and file changes, replay and queued delivery, event WebSocket close reasons, isolation between cookies, equal-revision refresh, and loopback HMR transport in both directions. End-to-end load measurements belong to the isolated regression environment, separately from Workbench traffic.
