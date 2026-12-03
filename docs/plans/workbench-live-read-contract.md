# Workbench live reads

Scope: one person using an instance from several Workbench tabs, including remote SSE, event WebSockets and Terminal. Keep existing role, Project/Session, Bot and payload-redaction rules. Do not add cross-account projection sharing or a new account policy. This follow-up is independent of the Show/tunnel/config changes.

## Admission and delivery

Reuse the private authority witness that landed in #4603 (`17b17da9f`), with no Show Page predicate for an instance stream. Baseline the canonical decision once per stable connection. Never share grants across sockets or sign a new credential based on a cache hit. The witness covers the config/hostname/reset files, effective authorization revision including memory-only acknowledgments, binding/device/session records, and the resolver's grant and retry deadlines. On change, the canonical resolver revalidates or the stream closes. Unknown state fails closed without signing the owner out.

A queued item is not authorized. Workbench runs its existing type/role check, event visibility and payload redaction before formatting a frame. **Immediately before each handoff** check the connection witness; no intervening await. No frame whose final check observes revocation or expiry is handed off. A commit concurrent with an already-started final check may cross that one frame per direction; bytes already handed to ASGI, the PTY, OS or tunnel buffers can still arrive. Idle bounds (Workbench heartbeat; Terminal 1 s) govern closure, not permission to send. Keep trusted address-retirement notifications and their receipt precedence. The event WS is read-only.

For Terminal also check before accept and `open()` (which may attach/spawn/replace), after open before `ready`, after receive and immediately before the PTY write or resize, and before output/exit. An input already inside `_write_all` may finish. On denial use normal disconnect cleanup, never terminate a persistent session or reopen it. Drain only output already available, up to 64 KiB, with no waiting to fill a frame. Every remote frame has its own witness; no batch or clock-based grace.

## Unread and health

#4605 already computes one Session unread map in the `GET /api/inbox` read transaction and reuses it for cards and badges. `POST .../mark-read` reads only the target Session's pre-change count and reuses the post-change map for both totals. Keep this indexed storage path. Unread event projections still read canonical data for their recipient; no new projection cache or trust in publisher-supplied counts. This does **not** claim a single aggregate computation across all tabs. Measure remaining fan-out separately from #4605's HTTP savings.

`GET /health` skips cookie config loading only for a loopback peer **and** Host, with no forwarding and no Direct ingress; it sets the same local context. Host validation, Direct's live-host gate, Docker, setup networking, tunnel/proxy and all other methods/paths keep their checks.

## Validation order

1. The harness operator owns the historical `28852fd47` baseline, and a matched baseline on merged master including #4605 and #4603. Freeze the synthetic seed, runtime and windows. No runs on user data.
2. Hermetic owner fixtures: allowed vs signed-out/revoked/expired, post-projection delivery, idle and active Terminal, origin/Host negatives, and preservation of the owner's session/data. No new member-role matrix.
3. Exact-head security and Codex reviews, required CI, and a matched final run: 0/1/several owner tabs (SSE and WS), unread deliveries, strict-loopback vs simulated tunnel health, idle/active Terminal. Record full resolves, config loads, per-delivery unread SQL, correctness, CPU/health tails and interactive latency. A fixed 4 MiB synthetic Terminal output must be byte-exact and achieve at least 80% of baseline throughput (median of three matched runs). Report the actual SHAs and results; don't attribute earlier landings' wins to this patch.
