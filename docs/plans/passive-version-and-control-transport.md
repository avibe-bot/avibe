# Passive version and control transport latency

Cold release feeds delay page polls, and sequential control requests repeatedly pay connection setup. Keep the work live, but move passive discovery off the request path and reuse only connections.

- Scope non-waiting cold reads to the version route. Reuse the feed single-flight, error backoff and write ordering; retain valid stale data for 24 hours after freshness expires. Gate upstream replies in a route test: existing cache tests exercise synchronous callers or replace the version provider entirely.
- Pool stateless device JSON connections per worker, leaving owner checks, request headers, redirects, environment, TLS and pinned pairing intact. Count accepted connections and inspect subsequent requests against a loopback server; request stubs cannot detect cookie or socket reuse.
- Revalidate Controller endpoint identity for each health or turn read. Share only on the same loop and generation, retire on failure or rotation and close on shutdown. Exercise real keep-alive sockets and descriptor changes because existing per-call mock transports hide stale connections.

No schema, protocol, UI or copy changes. Verify focused Python suites and changed-file lint, SQLite results and diff checks before delivery.
