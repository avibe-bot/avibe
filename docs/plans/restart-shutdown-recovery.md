# Restart: shutdown and recovery

Goal: reduce restart latency without changing persisted data, readiness or caller admission. Measure separate stages against the same installed schema; component timings are not an end-to-end SLA.

- Dispatch the supervisor locally only without caller provenance; exercise cold imports and remote denial at the actual entry point (parser tests alone miss it).
- Reuse loop-owned iLink connections, keeping polling independent of shutdown notification. Test request deadlines, ownership and cleanup rather than just successful responses.
- Seek the last response of each interrupted owner, then reject impossible calls before parsing. Exercise escaped values, newer finals, malformed payloads, settlement counts and query plans with and without statistics. Leave input discovery unchanged.
- Defer Git discovery; check constructor and concurrent access separately from injected Git tests.
- Report the schema path selected during preflight, diagnose prefix failures, and reproduce an interrupted start in isolated homes. Keep rollback and recorded error handling intact.
