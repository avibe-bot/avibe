# Forever Watch retries and report recovery

## Background and goal

A temporary loss of a working directory or executable used to retire every affected forever command Watch. A second failure could hide that retirement: after an ambiguous native start, restart replayed the report and ultimately canceled its Run without leaving a notification. Keep monitoring through waiter errors and preserve one owner handoff per incident without repeating an unconfirmed prompt.

## Contract

- Persist the activation, first failure, capped count and next UTC attempt in existing Watch metadata. Wait 30, 60, 120, 240, then 300 seconds, or the configured delay if longer. A restart waits out the balance. Events, marked quiet cycles and configured waiting codes end the streak. A changed waiter or resume starts fresh. Lifetime, permissions, operator controls, burst protection and job/once lifecycle still apply. No revival of retired Watches.
- Commit one informational owner hook with failure three. It has no event instructions and does not fence subsequent cycles or event delivery. Show only the last bounded, redacted diagnostic or a plain startup reason, and use the Harness clock format for the next try.
- Before Session admission, resume the original Run. Model recovery still gates admission. After admission, let the exact Delivery decide. Native acceptance ends the obligation even if the Turn fails. When system retirement, an exhausted prewrite budget or an unknown start prevents confirmation, settle the report before generic cancellation. Retry the same deduplicated Workspace fallback until receipted. An explicit cancellation is not a failure. Archive must not race a possible native write: its Turn retains settlement authority.

## Verification

- [x] HFR-505: nine SQLite-backed monitors, simulated 27-minute outage, restarts, one receipt each and nine subsequent events.
- [x] HFR-506: uncertain starts, forced refresh, no-write exhaustion, archive races and deliberate stop. Check accepted and pre-admission paths separately at the failure outbox.
- [ ] Release verification: an actual cold restart and unavailable volume on an isolated installation.
