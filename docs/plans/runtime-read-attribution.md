# Runtime read attribution and file-read hygiene

Silent process I/O bursts cannot be assigned to database queries from timestamps. Before considering indexes, measure controller and UI activity without persistent state, SQL collection or any changes to public health/status.

- Track fixed-name outer operations. Sample the process counter at serialized boundaries, not per row or across long-lived waiters. Test nested and concurrent spans, cancellation, unavailable counters and local-only access. Inclusive deltas are not additive; even exclusive spans can include unrelated, uninstrumented work.
- Preserve `/api/logs` including the exact per-source badges used by LogsPanel. An unseen generation needs one count even when unselected; unchanged unselected files need only stat. Test this distinction and text-mode parity through append, replacement and rotation, not just formatted examples.
- Read job metadata once per inspection. Keep durable result decoding and Watch checks, then repeat inspection just before removal. Test read counts and changes between inspections; existing retention tests cover age and ownership but not stale settlement evidence.

## Sampling

- Controller: `GET /internal/read-stats` over the existing local control IPC (restricted Unix socket or authenticated Windows control endpoint).
- UI: `POST /api/internal/read-stats` with the existing local CLI proof, directly over loopback. Forwarded requests do not qualify. Neither public health nor default status carries diagnostics.
- Each request logs at most five nonzero exclusive byte totals in its process. No background timer. `uptime_s` starts when instrumentation loads; `total_process_read_bytes` is the OS charge since process start. `counter_available=0` means byte measurement is unavailable. Times and call counts still work. `rows_returned` is populated only where already materialized.
- A Watch cycle counts its storage calls, not time waiting on an external command. A scheduler tick covers definition refresh separately from enqueue; transcript hydration follows carry projection. Recovery counts scan pages. UI Runs requests may contain measured storage operations: expect overlap.

Compare successive snapshots in quiet and active windows within each process lifetime. Only `exclusive_read_bytes` is additive. `unattributed_read_bytes` subtracts those completed spans from the process total, so includes startup, overlap and work still in flight. Do not infer a savings target or authorize schema changes from these counters alone.
