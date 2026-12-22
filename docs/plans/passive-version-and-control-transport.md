# Passive version polling and local Controller IPC

Cold version polls waited on remote feeds (observed median 2,826 ms, maximum 3,758 ms). Repeated health and turn-state reads also opened new local connections even within a single device readiness check. Address these two costs without changing the UI, schema or authorization decisions.

- Only `GET /api/version` starts cold feed refreshes without waiting for them. Keep single-flight reads, error backoff and write ordering. Serve valid stale data for up to 24 hours after fresh expiry. Hold both upstream responses in a route test to prove the poll returns first; direct cold reads and explicit checks still wait.
- Revalidate Controller identity on each health or turn-state read. Share the cookie-rejecting client only on the same event loop and endpoint generation. Retire it on transport failure, rotation, idle expiry or loop shutdown. Verify real Unix socket reuse and replacement, Windows descriptor changes, error translation and cleanup.

## Why external HTTPS pooling is excluded

In a 48-hour sample of 29 manifest and health-day PUTs, 18 were 11 minutes to 37 hours apart, six overlapped on different threads, and only five were sequential within 2.4–5.5 seconds. Even those five could land on different workers in the 40-thread pool. Reuse would be rare, while a half-open connection after sleep or a network change could consume a full 5, 8 or 20 second timeout. Leave the external permissions and remote-access transports unchanged.
