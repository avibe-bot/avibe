# Startup version feeds and local Controller IPC

Cold version polls waited on two remote feeds (observed median 2,826 ms, maximum 3,758 ms). Repeated health and turn-state reads also opened new local connections even within a single device readiness check. Address these costs without changing the UI, schema or authorization decisions.

## Version discovery

`VersionBadge` must not interpret a skipped check as confirmation that the current version is up to date. `deviceLink.ts` and `deviceLinkState.ts` also read `/api/version` for `device_channel`. Warm the inputs rather than changing the response.

- After Uvicorn starts accepting traffic and the migration readiness gate clears, the serving standalone package runtime starts one background pass over the release index and package metadata. Neither source deployments nor Desktop use these feeds.
- A cold request still waits for actual results, joining any startup fetch already underway. Successful warm-up saves the next poll both upstream reads. Startup failures are debug-only and do not cache a speculative error. Explicit checks remain fresh and take precedence over older writes. Keep the existing five-minute fresh TTL and one-hour stale window.
- Hold upstream responses in tests to prove startup returns without waiting while a racing poll waits. Check immediate retries after failed warm-up. A first poll that wins the race or arrives after the stale window can still pay the remote latency.

## Local IPC only

Revalidate Controller identity on each health or turn-state read. Share the cookie-rejecting client only on the same event loop and endpoint generation. Retire it on transport failure, rotation, idle expiry or loop shutdown. Verify real Unix socket reuse and replacement, Windows descriptor changes, error translation and cleanup.

In a 48-hour sample of 29 manifest and health-day PUTs, 18 were 11 minutes to 37 hours apart, six overlapped on different threads, and only five were sequential within 2.4–5.5 seconds. Even those five could land on different workers in the 40-thread pool. Reuse would be rare, while a half-open connection after sleep or a network change could consume a full 5, 8 or 20 second timeout. Leave the external permissions and remote-access transports unchanged.
