# Desktop notification eligibility and neutral reply titles

## Contract

Suppress Desktop terminal notifications only for successful recurring command
Tasks. Preserve failed/canceled commands, one-shot command completion, scheduled
Agent reports, Run records, lifecycle events, and Web/iOS push behavior. Both the
normal detail lookup and the overloaded no-lookup path must apply this rule.

Change only the native `answerRequested.title` catalog entry to `New reply` /
`新回复`. Preserve message previews, fallback bodies, quick-reply buttons, native
reply actions, and the same-turn successful-completion deduplication from #4218.

## Ownership and compatibility

The server records the definition's cron expression inside the existing command
snapshot, both at enqueue and when the executor refreshes the executed snapshot.
It projects this fact as optional `command_cron` in `runs.updated`; command text
and output never enter the event. This is provenance, not shared notification
policy. The Desktop filter owns suppression before either delivery branch, and
the detail path can also read `metadata.command.cron`.

Absent cron evidence (old server/old Run) preserves existing behavior. No lookup
of a mutable or deleted Task is required after execution. No persistence migration,
notification preference, TTL, Task setting, or other client policy changes.

## Validation

- Producer: isolated stores prove the executed command snapshot and terminal
  event preserve cron provenance even if the definition changes; existing Run
  completion and timestamp tests remain applicable.
- Consumer: real notification loop with controlled transport/sink proves only
  recurring command success is suppressed, with and without a Session, under
  ordinary load and lookup overload. Detail-only evidence is also consumed.
- Native rendering: both shipped catalogs yield neutral titles while preserving
  the source and message body. Existing answer-action and same-turn dedup tests
  remain applicable.
- Focused Python/Rust tests, catalog checks and local builds precede an English
  non-draft PR. Exact-head CI and Codex review are the delivery gates.

Device delivery is deferred until owner-authorized merge, a signed test release,
Agent smoke checks, and owner acceptance. Local tests are not device acceptance.

## Progress

- [x] Scope and producer/consumer paths inspected on live master
- [x] Implementation and focused regression checks: 671 Python and 93 Rust
  notification-related tests passed
- [x] Local builds: Web UI, Desktop frontend and unsigned native binary passed
- [ ] Exact-head PR CI/review; hand back without merging
