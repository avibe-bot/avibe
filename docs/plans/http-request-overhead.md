# HTTP request overhead

The UI compatibility dispatcher already awaits coroutine hooks in request context, but queues every synchronous hook separately. Keep ordering, early returns, errors, header values and cookie policy intact. Leave file access, session authorization, SQLite, compression and slow logging on workers. Verify through real HTTP dispatch counts and a blocked-read loop-tick test; response-only tests miss scheduling regressions.

Use immutable network inputs for read-only checks. Never reuse admission decisions; authorization refresh and the role-filtered config serializer still need detached data. Verify config replacement and mutation isolation, including remote rejection.

Skip only redundant built-in Agent repair. Scope its receipt to a physical SQLite connection, database path and config revision, counting both local and external writes. Record the **pre**-repair state so a racing commit cannot be certified. Always re-read the caller's catalog and default. Verify warm reuse and repairs after external changes, config edits and home switches; single-request tests miss stale receipts. No persistent state or migration.
