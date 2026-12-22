# Restart: shutdown and recovery

Goal: reduce restart latency without changing persisted data, readiness or caller admission. Measure separate stages against the same installed schema; component timings are not an end-to-end SLA.

- Dispatch the supervisor locally only without caller provenance; exercise cold imports and remote denial at the actual entry point (parser tests alone miss it).
- Keep iLink HTTP requests independent across sleep and network changes. Cap `notify_stop` at 1.5 s. The transport owns the drain and notification; `shutdown()` waits at most 3.5 s for completion and skips absent or finished loops. Cover timeout, late completion and a closed loop in CI.
- Seek the last response of each interrupted owner and inspect single-block responses directly. Exercise escaped values, newer finals, malformed payloads, settlement counts and query plans with and without statistics. Leave input discovery unchanged.
- Defer Git discovery; check constructor and concurrent access separately from injected Git tests.
- Report the schema path selected during preflight, diagnose prefix failures, and reproduce an interrupted start in isolated homes. Keep rollback and recorded error handling intact.

For the final WeChat revision, quiet-window validation is static only (Ruff, Python compilation, SQLite results checker and diff checks). GitHub Actions runs the tests.
